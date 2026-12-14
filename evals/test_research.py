"""Research eval: the golden providers' register facts and website-service recall.

The register facts are asserted exactly against the register database (the dossier's
status, expiry and registration groups are the database rows). The website services come
from the recorded extraction cache (``data/private/extraction/<abn>.json``) — the eval
calls no model. It skips visibly while the register database or a golden provider's
extraction cache is absent, so it stays green on a data-less checkout.

The macro recall is asserted against the owned floor in ``thresholds.yaml``.
"""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from ndis.adapters.extraction_labels import labelled, read_labels
from ndis.adapters.extraction_store import CachedExtractionStore
from ndis.adapters.sqlite_repository import SqlAlchemyProviderRepository, create_sqlite_engine
from ndis.adapters.thresholds import read_thresholds
from ndis.domain.research import register_findings, service_recall
from ndis.domain.taxonomy import Service

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = Path(__file__).with_name("research_golden.yaml")
LABELS = Path(__file__).with_name("extraction_labels.yaml")
THRESHOLDS = Path(__file__).with_name("thresholds.yaml")
DEFAULT_DB = ROOT / "data" / "ndis.db"
DEFAULT_EXTRACTION_DIR = ROOT / "data" / "private" / "extraction"


def _read_golden(path: Path) -> tuple[tuple[str, str], ...]:
    """Parse the small ``providers:`` list of ``abn``/``name``/``labelled_by`` blocks."""
    providers: list[tuple[str, str]] = []
    current: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.rstrip()
        if not line or line.lstrip().startswith("#") or line.startswith("providers:"):
            continue
        if line.startswith("- "):
            current = {}
            providers.append(("", ""))
            line = "  " + line[2:]
        if not line.startswith("  ") or ":" not in line:
            continue
        field, _, value = line.strip().partition(":")
        if field in ("abn", "name"):
            current[field] = value.strip().strip('"')
            providers[-1] = (current.get("abn", ""), current.get("name", ""))
    return tuple(entry for entry in providers if entry[0])


@pytest.mark.eval
def test_research_golden_register_facts_and_service_recall() -> None:
    golden = _read_golden(GOLDEN)
    assert len(golden) >= 8, "the research golden set needs at least eight providers"
    labels = {site.provider_key: frozenset(site.services) for site in labelled(read_labels(LABELS))}
    # Skip before opening the database: creating an empty file would un-skip the
    # register-backed suites on a later data-less run.
    if not DEFAULT_DB.is_file():
        pytest.skip(f"register database not loaded yet: {DEFAULT_DB} is missing")
    engine = create_sqlite_engine(DEFAULT_DB)
    repository = SqlAlchemyProviderRepository(engine)
    store = CachedExtractionStore(engine, DEFAULT_EXTRACTION_DIR)

    predicted: dict[str, frozenset[Service]] = {}
    truth: dict[str, frozenset[Service]] = {}
    missing: list[str] = []
    for abn, _name in golden:
        matches = repository.find_by_abns([abn])
        assert matches, f"golden provider {abn} is not on the register"
        provider = matches[0]
        findings = register_findings(provider, (), datetime.now(UTC).date())
        by_kind = {finding.kind: finding.value for finding in findings}
        # The dossier's register facts are exactly the database rows.
        assert by_kind["status"] == provider.registration_status
        assert by_kind["expiry"] == provider.registration_expires_on.isoformat()
        groups = {finding.value for finding in findings if finding.kind == "registration_group"}
        assert groups == {group.name for group in provider.registration_groups}

        profile = store.load(abn)
        if profile is None:
            missing.append(abn)
            continue
        predicted[abn] = frozenset(profile.services())
        truth[abn] = labels.get(abn, frozenset())

    if missing:
        pytest.skip(f"{len(missing)} of {len(golden)} golden providers lack an extraction cache")

    recall = service_recall(predicted, truth)
    assert recall is not None, "no golden provider has a labelled service"
    thresholds = read_thresholds(THRESHOLDS)
    assert recall >= thresholds.research_service_recall, (
        f"research service recall {recall:.3f} is below the owned gate "
        f"{thresholds.research_service_recall}"
    )

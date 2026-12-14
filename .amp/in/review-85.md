**Review (ticket 25 scaffold) — APPROVE**

Verified on the owner's Mac, not from the builder's summary:

- [x] AC "image builds locally": `docker build -t ndis-navigator:scaffold .` green (Docker 29.5.3, multi-stage python-build → web-build → runtime).
- [x] Container boot smoke: `/meta` → 200 from the built image with no data mounted.
- [x] Env names in `fly.toml` `[env]` match the runtime readers exactly (`NDIS_DB_PATH`, `REGISTER_CSV_PATH`, `RULE_INDEX_PATH`, `EMBEDDING_CACHE_PATH`, `EXTRACTION_DIR`, `PAGES_DIR` — src/ndis/api/dependencies.py:59-79).
- [x] `.dockerignore` keeps `data/private/` and `data/private/cost/` out of the image; nothing private can enter the build context.
- [x] Deploy-plan alignment: syd region, 512mb shared-cpu-1x, `ndis_data` volume at `/data`, suspend semantics per `docs/deploy.md`.

Non-blocking note for ticket 26: the deploy plan's volume layout lists `maps_brisbane.db` as a runtime file, but grep shows no runtime reader (`src/ndis/adapters/maps_sqlite.py` is used only by build-time scripts) — geo ranking appears materialized into `ndis.db`. Verify at ticket 26 whether the file is needed on the volume at all, and fix the plan doc if not.

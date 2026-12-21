export { ANSWER } from './answer'
export { AMBIGUOUS } from './ambiguous'
export {
  AMBIGUOUS_MESSAGE,
  FIRST_MESSAGE,
  FOLLOW_UP_MESSAGE,
  PENDING_LOCALITY,
  PENDING_REASK,
  REPLY_1,
  REPLY_2,
  REPLY_PENDING,
  REPLY_REFUSAL,
  REPLY_RESUMED,
  STANDALONE_QUESTION,
  THREAD,
  THREAD_FULL_DETAIL,
  THREAD_ID,
  THREAD_NOT_FOUND_DETAIL,
  TURN_1,
  TURN_2,
} from './chat'
export {
  DOSSIER,
  DOSSIER_ABR_NOT_CONFIGURED,
  DOSSIER_ABR_UNAVAILABLE,
  DOSSIER_AGENT,
  DOSSIER_LIMIT_HIT,
  DOSSIER_NO_WEBSITE,
  PENDING_PROVIDER,
  REPLY_DOSSIER,
  REPLY_DOSSIER_CACHED,
  REPLY_NOT_ON_REGISTER,
  REPLY_PROVIDER_PENDING,
} from './dossier'
export { EMPTY } from './empty'
export { LOCALITY } from './locality'
export { META, META_UNCONFIGURED } from './meta'
export { REFUSAL } from './refusal'
export { SERVICE, UNKNOWN_SERVICE } from './service'

/** The `detail` the API sends when the model endpoint cannot be reached. */
export const ERROR_DETAIL = 'intent parse failed: the model endpoint did not answer (fixture)'
export const ERROR_STATUS = 502

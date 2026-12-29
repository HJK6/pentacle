// pentacle-chat-core public API barrel.
// Re-exports every public symbol from the platform-neutral chat-stream
// event/model core modules. `export *` is used so both values and types
// surface; a collision check confirmed there are no duplicate export names
// across these modules.
export * from './types/pentacle';
export * from './services/chatVideo';
export * from './services/pentacleEventUtils';
export * from './services/pentacleEventBuckets';
export * from './services/pentacleEventInterpreter';
export * from './services/pentacleHosts';
export * from './services/pentacleEventFlowDiagnostics';
export * from './services/optimisticMatch';
export * from './services/pentacleStreamReducer';
export * from './services/messageSummary';
export * from './services/threadFactLabels';
export * from './services/pentacleChatModel';
export { decodeThreadOrigin, threadOriginSequence, type ThreadOrigin } from './services/threadOrigins';
export { MESSAGE_DUTY_LABELS, applyPentacleMessageDuty, resolveMessageDuty } from './services/messageDuty';
export * from './services/markdown';
export * from './services/utcProse';
export { buildWebTranscriptDisplayBody } from './services/webTranscriptDisplay.cjs';
export type {
  WebTranscriptAssistantBlock,
  WebTranscriptBlock,
  WebTranscriptDisplayBody,
  WebTranscriptDisplayInput,
  WebTranscriptInline,
  WebTranscriptLocalFileAction,
  WebTranscriptTextPart,
} from './services/webTranscriptDisplay.cjs';
export * from './services/questionAnswerFormat';
export * from './services/questionSnooze';
export * from './services/questionCard';
export * from './services/questionCardTime';
export * from './services/questionAnswerFormat.examples';
export * from './services/questionPager';
export * from './utils/telemetry';
export * from './utils/telemetryEvents';

// host configuration injection seam. `getHostOrder` is intentionally NOT re-exported
// from here because `pentacleChatModel` already re-exports it (both names refer
// to the same delegating function); `export *`-ing it from both modules would
// produce an ambiguous re-export. The host installs config via
// `setHostConfigProvider`; `getHostTheme` and the seam types round out the API.
export {
  setHostConfigProvider,
  getHostTheme,
  type HostConfigProvider,
  type HostTheme,
} from './services/hostConfig';

export * from "./services/daemonUpdates";
export * from './services/workLanes';
export { readableLaneRowStatus } from './services/webLaneStatus';
export * from './services/lanesMap';
export type { LaneViewDefaultGoal, LaneViewExternal, LaneViewGoal, LaneViewGoalState, LaneViewInventory, LaneViewLane, LaneViewLaneRef, LaneViewMember, LaneViewProject, LaneViewProjectRef, LaneViewSeat } from './types/laneViewTypes';

export { buildDashboardEmbedPath, buildDesignPath, isCatalogDashboardId, isDesignLink, parseDashboardEmbedPath, parseDashboardLinkEvent } from './services/dashboardLinks';
export type { CatalogDashboardLink, CatalogDashboardTarget, DashboardLink, DesignLink, DesignPresentation, DesignTarget } from './services/dashboardLinks';

export { buildDirectStart, hostProfile, buildSpawnRequest, createSpawnIntentKeeper, classifySpawnFailure } from './services/spawnIntent.cjs';
export type { SpawnCatalog, SpawnRequest } from './services/spawnIntent.cjs';

export * from './services/threadTimeline';
export * from './services/threadRecord';
export * from './services/threadLaneGroups';
export * from './services/threadMarks';
export * from './services/threadStatusFacts';
export * from './services/threadSummary';

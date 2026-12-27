import type {
  AccountRef,
  AnalyzerProvenanceDocument,
  AnalyticsUpdateDocument,
  ConversationRef,
  MetricProvenanceDocument,
  SliceProvenanceDocument,
} from './analyticsContract';
import type { AnalyticsDateRange } from './analyticsRange';
import type { Counting } from '../protocol/types';

export interface AnalyticsTopicMetric {
  id: string;
  label: string;
  volume: number;
  sharePercent: number;
  trendPercent: number | null;
}

export interface AnalyticsTrendPoint {
  at: string;
  value: number;
  sampleCount: number;
}

export interface AnalyticsResponseMetrics {
  averageHandlingMinutes: number | null;
  silencePercent: number | null;
  turns: number | null;
  responseCoverage: number | null;
  responseOpportunityCount: number;
  respondedCount: number;
  provenance: MetricProvenanceDocument;
}

export interface AnalyticsCreatorMetrics {
  conversationCount: number;
  participantCount: number;
  messageCount: number;
  inboundMessageCount: number;
  outboundMessageCount: number;
  averageMessagesPerConversation: number | null;
  averageResponseSeconds: number | null;
  averageSentimentScore: number | null;
  responseCoverage: number | null;
  provenance: MetricProvenanceDocument;
}

export interface AnalyticsConversationInsight {
  conversationRef: ConversationRef;
  unreadCount: number;
  messageCount: number;
  averageSentimentScore: number | null;
  averageResponseSeconds: number | null;
  responseCoverage: number | null;
  topicCounts: Readonly<Record<string, number>>;
  engagementCounts: Readonly<Record<string, number>>;
  provenance: MetricProvenanceDocument;
  rangeProvenance: SliceProvenanceDocument;
}

export interface AnalyticsGraphSummary {
  sourceRevision: number;
  nodeCount: number;
  edgeCount: number;
  nodeCountsByKind: Readonly<Record<string, number>>;
  edgeCountsByRelation: Readonly<Record<string, number>>;
}

export interface AnalyticsReadModel {
  range: AnalyticsDateRange;
  accountRef: AccountRef;
  sourceRevision: number;
  analyzerProvenance: readonly AnalyzerProvenanceDocument[];
  metricProvenance: Readonly<Record<string, MetricProvenanceDocument>>;
  topics: readonly AnalyticsTopicMetric[];
  sentimentTrend: readonly AnalyticsTrendPoint[];
  response: AnalyticsResponseMetrics;
  /** The values over all messages, null while older messages are still counted. */
  creator: AnalyticsCreatorMetrics | null;
  allConversationsModel: boolean;
  graph: AnalyticsGraphSummary | null;
}

/** The values of dates that have no messages. */
export const noResults: { topics: AnalyticsTopicMetric[]; response: Omit<AnalyticsResponseMetrics, 'provenance'> } = {
  topics: [],
  response: { averageHandlingMinutes: null, silencePercent: null, turns: null, responseCoverage: null,
    responseOpportunityCount: 0, respondedCount: 0 },
};

export type AnalyticsFrameStatus = 'baseline' | 'model';

/** The messages of the chosen dates are still being counted. */
export interface AnalyticsCountingState {
  status: 'building';
  data: null;
  isRefreshing: false;
  message: string;
  previousStatus: null;
  /** The first and the last UTC day with messages in these dates, none, or null when the service didn't say. */
  days: readonly string[] | null;
  counting: Counting | null;
}

/** What follows a failed read: the app asks again by itself, asking again can help, or it can't. */
export type AnalyticsRecovery = 'repeats' | 'retry' | 'none';

export type AnalyticsReadState =
  | { status: 'renewing'; data: null; isRefreshing: false; message: null }
  | { status: 'loading'; data: null; isRefreshing: false; message: string }
  | { status: 'building'; data: AnalyticsReadModel; isRefreshing: false; message: string; previousStatus: AnalyticsFrameStatus }
  | AnalyticsCountingState
  | { status: 'unavailable'; data: null; isRefreshing: false; message: string }
  /** `repeating` means that the refresh failed and the app tries again. */
  | { status: AnalyticsFrameStatus; data: AnalyticsReadModel; isRefreshing: boolean; repeating?: boolean; message: string | null }
  | {
      status: 'error';
      data: AnalyticsReadModel | null;
      isRefreshing: false;
      /** What is wrong or what happens next, where more is known than that the read failed. */
      message: string | null;
      recovery: AnalyticsRecovery;
      previousStatus: AnalyticsFrameStatus | null;
    };

/** The tone of each day that is counted, between the first and the last day with messages. */
export interface AnalyticsToneDays {
  first: string | null;
  last: string | null;
  points: readonly AnalyticsTrendPoint[];
  /** The time from which on every message is counted: Infinity before the first day, -Infinity once all are. */
  countedFrom: number;
}

const trendPoints = (days: Counting['days']): AnalyticsTrendPoint[] => days
  .map((point) => ({ at: point.date, value: point.sentiment_score, sampleCount: point.message_count }))
  .sort((left, right) => Date.parse(left.at) - Date.parse(right.at));

export function toneDays(state: AnalyticsReadState): AnalyticsToneDays {
  if (state.data) {
    const points = state.data.sentimentTrend;
    return { first: points[0]?.at ?? null, last: points.at(-1)?.at ?? null, points, countedFrom: -Infinity };
  }
  const days = state.status === 'building' ? state.days : null;
  if (!days) return { first: null, last: null, points: [], countedFrom: Infinity };
  if (!days.length) return { first: null, last: null, points: [], countedFrom: -Infinity };
  const counting = state.status === 'building' ? state.counting : null;
  const [first, last] = [days[0], days.at(-1)!];
  return { first, last,
    points: trendPoints(counting?.days ?? []).filter(({ at }) => Date.parse(at) >= Date.parse(first) && Date.parse(at) <= Date.parse(last)),
    countedFrom: counting?.counted_from ? Date.parse(counting.counted_from) : Infinity };
}

export function adaptAnalyticsReadModel(update: AnalyticsUpdateDocument, range: AnalyticsDateRange): AnalyticsReadModel {
  const { creator_metrics: creator, graph } = update;
  return {
    range,
    accountRef: update.account_ref,
    sourceRevision: update.source_revision,
    analyzerProvenance: update.analyzer_provenance,
    metricProvenance: update.metric_provenance,
    topics: update.topics
      .map((topic) => ({
        id: topic.topic,
        label: topic.topic,
        volume: topic.volume,
        sharePercent: topic.percentage_of_total,
        trendPercent: topic.trend,
      }))
      .sort((left, right) => right.volume - left.volume || left.label.localeCompare(right.label)),
    sentimentTrend: trendPoints(update.sentiment_trend.trend),
    response: {
      averageHandlingMinutes: update.response_time_metrics.average_handling_time_minutes,
      silencePercent: update.response_time_metrics.silence_percentage,
      turns: update.response_time_metrics.turns,
      responseCoverage: update.response_time_metrics.response_coverage,
      responseOpportunityCount: update.response_time_metrics.response_opportunity_count,
      respondedCount: update.response_time_metrics.responded_count,
      provenance: update.response_time_metrics.provenance,
    },
    creator: creator && {
      conversationCount: creator.conversation_count,
      participantCount: creator.participant_count,
      messageCount: creator.message_count,
      inboundMessageCount: creator.inbound_message_count,
      outboundMessageCount: creator.outbound_message_count,
      averageMessagesPerConversation: creator.average_messages_per_conversation,
      averageResponseSeconds: creator.average_response_seconds,
      averageSentimentScore: creator.average_sentiment_score,
      responseCoverage: creator.response_coverage,
      provenance: creator.provenance,
    },
    allConversationsModel: update.all_conversations_model,
    graph: graph && {
      sourceRevision: graph.source_revision,
      nodeCount: graph.node_count,
      edgeCount: graph.edge_count,
      nodeCountsByKind: graph.node_counts_by_kind,
      edgeCountsByRelation: graph.edge_counts_by_relation,
    },
  };
}

function provenanceIsModel(provenance: AnalyzerProvenanceDocument | MetricProvenanceDocument): boolean {
  return provenance.mode === 'model' && provenance.calibration_status === 'calibrated';
}

export function classifyAnalyticsModel(model: AnalyticsReadModel): AnalyticsFrameStatus {
  const displayedProvenance = [
    ...model.analyzerProvenance,
    model.response.provenance,
    ...(model.creator ? [model.creator.provenance] : []),
  ];
  return model.allConversationsModel && displayedProvenance.every(provenanceIsModel)
    ? 'model'
    : 'baseline';
}

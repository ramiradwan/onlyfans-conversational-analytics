import type { AgentSessionPayload, CommandAction, CommandExecutePayload, CommandPolicy, CommandResultAckPayload } from '../protocol/types.mts';
import type { CommandState, DurableIngestOutbox } from './durable-outbox.mts';

type StoredCommand = CommandState['records'][string];
export type CommandResult = StoredCommand['result'];
type Outcome = Pick<CommandResult, 'status' | 'output' | 'error'>;
type Executor = { execute(action: CommandAction): Promise<Outcome> };
export interface CommandOptions {
  executor?: Executor;
  appliedConfig?: () => { command_policy: CommandPolicy } | null;
  persistence?: Partial<Pick<DurableIngestOutbox, 'loadCommandState' | 'saveCommandState'>>;
  now?: () => number;
  idFactory?: () => string;
}

const VALID_OUTCOMES = new Set(['accepted', 'succeeded', 'failed']);

export class UnsupportedCommandExecutor {
  execute(): Promise<Outcome> {
    return Promise.resolve({
      status: 'failed',
      output: null,
      error: {
        code: 'execution_error',
        detail: 'Command action is unsupported by the default executor',
        retryable: false,
      },
    });
  }
}

export class AgentCommandService {
  persistence: NonNullable<CommandOptions['persistence']>;
  executor: Executor;
  readonly appliedConfig;
  readonly now;
  readonly idFactory;
  records: Map<string, StoredCommand>;
  pendingCommandIds: Set<string>;
  inFlight: Map<string, Promise<CommandResult>>;
  initialization: Promise<void> | null;

  constructor(options: CommandOptions = {}) {
    this.persistence = options.persistence ?? {};
    this.executor = options.executor ?? new UnsupportedCommandExecutor();
    this.appliedConfig = options.appliedConfig ?? (() => null);
    this.now = options.now ?? (() => Date.now());
    this.idFactory = options.idFactory ?? (() => crypto.randomUUID());
    this.records = new Map();
    this.pendingCommandIds = new Set();
    this.inFlight = new Map();
    this.initialization = null;
  }

  async initialize() {
    if (this.initialization !== null) return this.initialization;
    this.initialization = this.#load();
    return this.initialization;
  }

  async execute(payload: CommandExecutePayload, session: AgentSessionPayload, correlationId: string | null = null) {
    await this.initialize();
    const active = this.inFlight.get(payload.command_id);
    if (active) return structuredClone(await active);
    const existing = this.records.get(payload.command_id);
    if (existing) return structuredClone(existing.result);

    const execution = this.#executeOnce(payload, session, correlationId);
    this.inFlight.set(payload.command_id, execution);
    try {
      return structuredClone(await execution);
    } finally {
      this.inFlight.delete(payload.command_id);
    }
  }

  async acknowledge(payload: CommandResultAckPayload) {
    await this.initialize();
    const record = this.records.get(payload.command_id);
    if (
      !record
      || record.creator_account_id !== payload.creator_account_id
      || record.result.result_id !== payload.result_id
    ) return false;
    if (!this.pendingCommandIds.delete(payload.command_id)) return true;
    await this.#persist();
    return true;
  }

  async pendingResults(creatorAccountId: string | null = null) {
    await this.initialize();
    return [...this.pendingCommandIds]
      .map((commandId) => this.records.get(commandId))
      .filter((record) => record !== undefined)
      .filter((record) => creatorAccountId === null || record.creator_account_id === creatorAccountId)
      .map((record) => structuredClone(record));
  }

  async storedResult(commandId: string) {
    await this.initialize();
    const record = this.records.get(commandId);
    return record ? structuredClone(record.result) : null;
  }

  async #load() {
    const saved = await this.persistence.loadCommandState?.();
    if (
      !saved
      || saved.version !== 1
      || saved.records === null
      || typeof saved.records !== 'object'
    ) return;
    for (const [commandId, record] of Object.entries(saved.records)) {
      if (record?.result?.command_id === commandId) {
        this.records.set(commandId, structuredClone(record));
      }
    }
    const pending = Array.isArray(saved.pending_command_ids)
      ? saved.pending_command_ids
      : [];
    for (const commandId of pending) {
      if (this.records.has(commandId)) this.pendingCommandIds.add(commandId);
    }
  }

  async #executeOnce(payload: CommandExecutePayload, session: AgentSessionPayload, correlationId: string | null) {
    let outcome: Outcome;
    if (payload.creator_account_id !== session.creator_account_id) {
      outcome = this.#refused('Command account does not match the active Agent binding');
    } else if (
      payload.connection_id !== session.connection_id
      || payload.fencing_token !== session.fencing_token
    ) {
      outcome = this.#refused('Command fencing token is not current');
    } else {
      const policy = this.appliedConfig()?.command_policy ?? null;
      if (!policy?.allowed_actions?.includes(payload.action.type)) {
        outcome = this.#refused(
          'Command action is not allowed by the applied configuration',
        );
      } else if (
        payload.action.type === 'message.send'
        && payload.action.text.length > policy.max_text_length
      ) {
        outcome = this.#refused(
          'Command action exceeds the applied configuration limits',
        );
      } else if (
        policy.require_idempotency
        && payload.idempotency_policy !== 'deduplicate'
      ) {
        outcome = this.#refused(
          'Command idempotency policy is not allowed by the applied configuration',
        );
      } else if (Date.parse(payload.deadline) <= this.now()) {
        outcome = {
          status: 'failed',
          output: null,
          error: {
            code: 'deadline_exceeded',
            detail: 'Command deadline has passed',
            retryable: false,
          },
        };
      } else {
        try {
          outcome = this.#normalizeOutcome(
            await this.executor.execute(structuredClone(payload.action)),
          );
        } catch {
          outcome = {
            status: 'failed',
            output: null,
            error: {
              code: 'execution_error',
              detail: 'Command executor failed',
              retryable: false,
            },
          };
        }
      }
    }

    const result = {
      command_id: payload.command_id,
      result_id: this.idFactory(),
      status: outcome.status,
      completed_at: new Date(this.now()).toISOString(),
      output: outcome.output,
      error: outcome.error,
    };
    this.records.set(payload.command_id, {
      creator_account_id: payload.creator_account_id,
      result: structuredClone(result),
      correlation_id: correlationId,
    });
    this.pendingCommandIds.add(payload.command_id);
    await this.#persist();
    return result;
  }

  #refused(detail: string): Outcome {
    return {
      status: 'failed',
      output: null,
      error: {
        code: 'rejected',
        detail,
        retryable: false,
      },
    };
  }

  #normalizeOutcome(outcome: Outcome): Outcome {
    if (!outcome || !VALID_OUTCOMES.has(outcome.status)) {
      return {
        status: 'failed',
        output: null,
        error: {
          code: 'execution_error',
          detail: 'Command executor returned an invalid outcome',
          retryable: false,
        },
      };
    }
    return {
      status: outcome.status,
      output: outcome.output ?? null,
      error: outcome.error ?? null,
    };
  }

  async #persist() {
    if (!this.persistence.saveCommandState) return;
    await this.persistence.saveCommandState({
      version: 1,
      records: Object.fromEntries(
        [...this.records.entries()].map(([commandId, record]) => [
          commandId,
          structuredClone(record),
        ]),
      ),
      pending_command_ids: [...this.pendingCommandIds],
    });
  }
}

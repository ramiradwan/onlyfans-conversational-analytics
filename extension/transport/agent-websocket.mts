import { DurableIngestOutbox } from './durable-outbox.mts';
import { AUTHORING_CAPABILITIES } from '../protocol/authoring-capabilities.mts';
import { parseAgentToBrainMessage, parseBrainToAgentMessage } from '../protocol/index.mts';
import type { AgentSessionPayload, CommandResultAckPayload, CommandExecuteMessage } from '../protocol/types.mts';
import { AgentCommandService, type CommandOptions, type CommandResult } from './agent-command-service.mts';
import { ReadOnlyAgentWebSocketClient, type SessionMessage, type SocketOptions } from './read-only-agent-websocket.mts';

export { LEASE_EXPIRED_CLOSE_CODE } from './read-only-agent-websocket.mts';

interface LocalOptions extends SocketOptions, Omit<CommandOptions, 'persistence'> {
  persistence?: NonNullable<SocketOptions['persistence'] & CommandOptions['persistence']>;
  commandService?: AgentCommandService;
  onCommand?: NonNullable<CommandOptions['executor']>['execute'];
  onCommandResultAcknowledged?: (payload: CommandResultAckPayload) => void;
}

export class AgentWebSocketClient extends ReadOnlyAgentWebSocketClient {
  readonly commandService;
  readonly onCommandResultAcknowledged;

  constructor(options: LocalOptions) {
    super({ ...options, capabilities: options.capabilities ?? AUTHORING_CAPABILITIES });
    const executor = options.executor ?? (options.onCommand ? { execute: options.onCommand } : undefined);
    const appliedConfig: CommandOptions['appliedConfig'] = options.appliedConfig ?? (() => {
      if (this.configClient?.activeDocument) return this.configClient.activeDocument;
      if (options.onCommand) {
        return {
          command_policy: {
            allowed_actions: ['message.send'],
            max_text_length: Number.MAX_SAFE_INTEGER,
            require_idempotency: true,
          },
        };
      }
      return null;
    });
    const persistence = options.persistence ?? (options.outbox instanceof DurableIngestOutbox ? options.outbox : undefined);
    this.commandService = options.commandService ?? new AgentCommandService({
      ...(persistence && { persistence }),
      ...(executor && { executor }),
      appliedConfig,
      ...(options.now && { now: options.now }),
      idFactory: this.idFactory,
    });
    this.onCommandResultAcknowledged = options.onCommandResultAcknowledged ?? (() => {});
  }

  protected override parseInbound(value: unknown) {
    return parseBrainToAgentMessage(value);
  }

  protected override parseOutbound(value: unknown) {
    return parseAgentToBrainMessage(value);
  }

  override matchesSession(message: SessionMessage) {
    // The local service checks the binding and fence itself so it can return a refusal.
    return message.type === 'command.execute' || super.matchesSession(message);
  }

  override acceptSession(session: AgentSessionPayload) {
    super.acceptSession(session);
    if (this.session !== session) return;
    const controls = this.connectionContext();
    void this.resendCommandResults(controls)
      .catch((error) => { if (!controls.signal.aborted) this.onValidationError(error); });
  }

  override async dispatch(message: SessionMessage, controls = this.connectionContext()) {
    controls.assertCurrent();
    if (message.type === 'command.execute') {
      await this.handleCommand(message, controls);
    } else if (message.type === 'command.result.ack') {
      const compaction = this.commandService.acknowledge(message.payload);
      this.onCommandResultAcknowledged(message.payload);
      await compaction;
    } else {
      await super.dispatch(message, controls);
    }
  }

  sendCommandResult(result: CommandResult, correlationId: string | null = null) {
    return this.sendBound('command.result', result, correlationId);
  }

  async handleCommand(message: CommandExecuteMessage, controls = this.connectionContext()) {
    controls.assertCurrent();
    if (!this.session) return;
    const result = await this.commandService.execute(
      message.payload,
      this.session,
      message.message_id,
    );
    controls.assertCurrent();
    this.sendCommandResult(result, message.message_id);
  }

  async resendCommandResults(controls = this.connectionContext()) {
    controls.assertCurrent();
    const pending = await this.commandService.pendingResults(
      this.session?.creator_account_id ?? null,
    );
    controls.assertCurrent();
    for (const record of pending) {
      this.sendCommandResult(record.result, record.correlation_id);
    }
  }
}

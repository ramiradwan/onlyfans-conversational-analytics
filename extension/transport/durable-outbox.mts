import type { CommandResultPayload } from '../protocol/types.mts';
import { DurableIngestOutbox as IngestionOutbox, INGESTION_STORES as coreStores } from './read-only-durable-outbox.mts';
import type { OutboxOptions } from './read-only-durable-outbox.mts';
import type { IngestionRows, IngestionStorage } from './ingestion-types.mts';

export * from './read-only-durable-outbox.mts';

export const COMMAND_STATE_KEY = 'state';
export const INGESTION_STORES = Object.freeze({ ...coreStores, commandResults: 'command_results' });

export interface CommandState {
  version: 1;
  records: Record<string, {
    creator_account_id: string;
    result: Omit<CommandResultPayload, 'connection_id' | 'fencing_token' | 'creator_account_id'>;
    correlation_id: string | null;
  }>;
  pending_command_ids: string[];
}

export interface AuthoringRows extends IngestionRows {
  command_results: { key: typeof COMMAND_STATE_KEY; state: CommandState };
}

export class DurableIngestOutbox extends IngestionOutbox {
  private readonly commandStorage: IngestionStorage<AuthoringRows>;

  constructor(options: Omit<OutboxOptions, 'storage'> & { storage: IngestionStorage<AuthoringRows> }) {
    super(options);
    this.commandStorage = options.storage;
  }

  async loadCommandState() {
    await this.initialize();
    return this.commandStorage.runTransaction(
      'readonly',
      [INGESTION_STORES.commandResults],
      async (tx) => structuredClone((await tx.get(INGESTION_STORES.commandResults, COMMAND_STATE_KEY))?.state ?? null),
    );
  }

  async saveCommandState(state: CommandState) {
    return this.queueMutation(() => this.commandStorage.runTransaction(
      'readwrite',
      [INGESTION_STORES.commandResults],
      async (tx) => {
        await tx.put(INGESTION_STORES.commandResults, {
          key: COMMAND_STATE_KEY,
          state: structuredClone(state),
        });
        if (this.invalidated) throw new Error('Account partition was invalidated');
      },
    ));
  }
}

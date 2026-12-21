import { ReadOnlyAgentWebSocketClient } from '../transport/read-only-agent-websocket.mts';

// The browser socket callback is synchronous. The model issues one frame at
// a time and must observe the work started by that frame before reading state.
// Session admission starts snapshot work directly, outside normal dispatch.
export class ObservedClient extends ReadOnlyAgentWebSocketClient {
  constructor(options) {
    const errors = [];
    super({ ...options, onValidationError: error => errors.push(error.message) });
    this.errors = errors;
  }

  dispatch(...args) {
    this.pending = super.dispatch(...args);
    return this.pending;
  }

  handleSyncRequired(...args) {
    this.pending = super.handleSyncRequired(...args);
    return this.pending;
  }

  reconcileLocalSnapshot(...args) {
    this.pending = super.reconcileLocalSnapshot(...args);
    return this.pending;
  }

  async receive(frame, label) {
    this.errors.length = 0;
    this.pending = null;
    this.socket.receive(frame);
    try {
      await this.pending;
    } catch (error) {
      if (!this.errors.length) throw error;
    }
    if (this.errors.length) throw new Error(`AgentWebSocketClient rejected ${label}: ${this.errors.join('; ')}`);
  }
}

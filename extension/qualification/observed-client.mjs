import { ReadOnlyAgentWebSocketClient } from '../transport/read-only-agent-websocket.mts';

// The browser socket callback is synchronous. The model issues one frame at
// a time and must observe the work started by that frame before reading state.
export class ObservedClient extends ReadOnlyAgentWebSocketClient {
  constructor(options) {
    const errors = [];
    super({ ...options, onValidationError: error => errors.push(error.message) });
    this.errors = errors;
  }

  async receive(frame, label) {
    this.errors.length = 0;
    this.socket.receive(frame);
    try {
      await this.delivery;
    } catch (error) {
      if (!this.errors.length) throw error;
    }
    if (this.errors.length) throw new Error(`AgentWebSocketClient rejected ${label}: ${this.errors.join('; ')}`);
  }
}

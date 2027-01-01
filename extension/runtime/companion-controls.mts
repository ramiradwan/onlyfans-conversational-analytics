import { CompanionChannelError, type CompanionChannel, type TaskEnd, type TaskWaiting } from '../transport/companion-channel.mts';
import type { BrowserTaskControl } from '../../shared/browser-tasks/wire.mts';
import type { CaptureCommand, ControlIdentity } from '../contracts/capture-control.mts';
import type { PairedTaskControls } from './paired-browser-tasks.mts';

export interface ControlCallbacks {
  onControl?: (action: string) => unknown;
  onBrowserTask?: (payload: BrowserTaskControl['payload'], controls: PairedTaskControls) => Promise<unknown>;
  onBrowserTaskEnd?: (end: TaskEnd) => Promise<unknown>;
  onBrowserTaskWaiting?: (kind: 'open' | 'end', value: TaskWaiting) => Promise<unknown>;
  onCaptureControl?: (payload: CaptureCommand, identity: ControlIdentity, guard: () => void) => Promise<unknown>;
}

interface ControlOptions extends ControlCallbacks {
  controlChannel: () => CompanionChannel | null;
  allowsFull: () => boolean;
  allowsControl: () => boolean;
  notifySurfaces: () => void;
  confirmRevocation: (channel: CompanionChannel) => Promise<void>;
}

const failure = () => new CompanionChannelError();

// A task's lifetime ends with the channel that delivered it. Reconnecting
// advertises the receiver without repeating a previous task.
export function createControlDispatch({
  controlChannel, allowsFull, allowsControl, notifySurfaces, confirmRevocation,
  onControl = () => {}, onBrowserTask, onBrowserTaskEnd, onBrowserTaskWaiting, onCaptureControl,
}: ControlOptions) {
  const seenControls = new Set<string>();
  const advertised = new WeakSet<CompanionChannel>();
  const applying = new WeakMap<CompanionChannel, number>();

  function advertise(channel: CompanionChannel) {
    if (onBrowserTaskEnd && channel.advertiseBrowserTasks && !advertised.has(channel)) {
      advertised.add(channel);
      void Promise.resolve(channel.advertiseBrowserTasks([])).then(ended => {
        if (ended === true && onBrowserTaskWaiting && channel.advertiseBrowserTaskWaiting) return channel.advertiseBrowserTaskWaiting();
        return false;
      }).catch(() => undefined);
    }
  }

  function attachControls(channel: CompanionChannel) {
    const lifetime = new AbortController();
    channel.onClose(() => lifetime.abort());
    channel.onControl?.((control) => {
      const { id, action } = control;
      if (action === 'browser.task.waiting' || action === 'browser.task.waiting.end') {
        if (!lifetime.signal.aborted && onBrowserTaskWaiting && channel === controlChannel() && (allowsFull?.() || allowsControl())) {
          void Promise.resolve().then(() => onBrowserTaskWaiting(action === 'browser.task.waiting' ? 'open' : 'end', control.waiting))
            .catch(() => undefined);
        }
        return;
      }
      if (action === 'browser.task.end') {
        // A notification only: the receiver matches it to an active task or ignores it.
        if (!lifetime.signal.aborted && onBrowserTaskEnd) void Promise.resolve().then(() => onBrowserTaskEnd(control.end)).catch(() => undefined);
        return;
      }
      if (action === 'browser.task') {
        const { payload } = control;
        const guard = () => {
          if (lifetime.signal.aborted || channel !== controlChannel() || !(allowsFull?.() || allowsControl())
            || payload?.creator_account_id !== channel.identity.creator_account_id) throw failure();
        };
        void Promise.resolve().then(() => {
          guard();
          if (!onBrowserTask) throw failure();
          return onBrowserTask(payload, { guard, signal: lifetime.signal, creatorAccountId: channel.identity.creator_account_id,
            notify: async status => {
              guard();
              await channel.rpc('agent.browser-task.report', { task_id: payload.task.task_id,
                admission_generation: payload.task.admission_generation, ...status });
            } });
        }).catch(() => undefined);
        return;
      }
      if (action === 'capture.control') {
        applying.set(channel, (applying.get(channel) ?? 0) + 1);
        const guard = () => {
          if (lifetime.signal.aborted || channel !== controlChannel() || !(allowsFull?.() || allowsControl())) throw failure();
        };
        void Promise.resolve().then(() => {
          guard();
          return onCaptureControl?.(control.payload, channel.identity, guard);
        }).catch(() => undefined).finally(() => {
          applying.set(channel, (applying.get(channel) ?? 1) - 1);
          notifySurfaces();
        });
        return;
      }
      if (seenControls.has(id)) return;
      seenControls.add(id);
      if (seenControls.size > 256) {
        const first = seenControls.values().next();
        if (!first.done) seenControls.delete(first.value);
      }
      if (action === 'companion.revoked') { void confirmRevocation(channel); return; }
      void Promise.resolve().then(() => onControl(action)).catch(() => undefined);
    });
  }
  return { attachControls, advertise, applyingControl: (channel: CompanionChannel) => !!applying.get(channel) };
}

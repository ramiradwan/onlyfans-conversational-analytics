import { useEffectEvent, useLayoutEffect } from 'react';

export function useReportExpiry(expiry: string | null | undefined, expire: () => void) {
  const clear = useEffectEvent(expire);
  useLayoutEffect(() => {
    if (!expiry) return;
    const deadline = Date.parse(expiry);
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    function checkExpiry() {
      if (!active) return;
      clearTimeout(timer);
      const remaining = deadline - Date.now();
      if (remaining <= 0) { active = false; clear(); }
      else timer = setTimeout(checkExpiry, Math.min(remaining, 2_147_483_647));
    }
    checkExpiry();
    window.addEventListener('focus', checkExpiry);
    document.addEventListener('visibilitychange', checkExpiry);
    return () => {
      active = false;
      clearTimeout(timer);
      window.removeEventListener('focus', checkExpiry);
      document.removeEventListener('visibilitychange', checkExpiry);
    };
  }, [expiry]);
}

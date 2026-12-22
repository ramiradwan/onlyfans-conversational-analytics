export async function openStream(request, path, options) {
  const controller = new AbortController();
  const signal = options.signal ? AbortSignal.any([options.signal, controller.signal]) : controller.signal;
  let timer;
  try {
    const deadline = new Promise((_, reject) => {
      timer = setTimeout(() => {
        controller.abort();
        reject(new Error('stream_unavailable'));
      }, 10000);
    });
    return await Promise.race([request(path, { ...options, signal }), deadline]);
  } finally { clearTimeout(timer); }
}

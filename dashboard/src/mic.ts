// Microphone -> 16 kHz mono 16-bit WAV, converted in the browser so the speech node needs no ffmpeg. The audio stays in
// memory: it is posted once to POST /voice and dropped; nothing is stored on this device.

export const RATE = 16000;
export const MAX_SECONDS = 55; // the speech node accepts 60 s at most

export function micSupported(): boolean {
  return typeof navigator !== "undefined" && !!navigator.mediaDevices?.getUserMedia
    && typeof MediaRecorder !== "undefined" && typeof AudioContext !== "undefined" && typeof OfflineAudioContext !== "undefined";
}

export function encodeWav(samples: Float32Array, rate = RATE): ArrayBuffer {
  const buf = new ArrayBuffer(44 + samples.length * 2);
  const v = new DataView(buf);
  const text = (at: number, s: string) => { for (let i = 0; i < s.length; i++) v.setUint8(at + i, s.charCodeAt(i)); };
  text(0, "RIFF"); v.setUint32(4, 36 + samples.length * 2, true); text(8, "WAVE");
  text(12, "fmt "); v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
  v.setUint32(24, rate, true); v.setUint32(28, rate * 2, true); v.setUint16(32, 2, true); v.setUint16(34, 16, true);
  text(36, "data"); v.setUint32(40, samples.length * 2, true);
  for (let i = 0; i < samples.length; i++) {
    const s = Math.max(-1, Math.min(1, samples[i]));
    v.setInt16(44 + i * 2, s < 0 ? s * 0x8000 : s * 0x7fff, true);
  }
  return buf;
}

async function toWav16k(recorded: Blob): Promise<Blob> {
  const ctx = new AudioContext();
  try {
    const decoded = await ctx.decodeAudioData(await recorded.arrayBuffer());
    const off = new OfflineAudioContext(1, Math.max(1, Math.ceil(decoded.duration * RATE)), RATE);
    const src = off.createBufferSource();
    src.buffer = decoded; // mixed down to the single output channel
    src.connect(off.destination);
    src.start();
    const out = await off.startRendering();
    return new Blob([encodeWav(out.getChannelData(0))], { type: "audio/wav" });
  } finally {
    void ctx.close();
  }
}

export type Recording = {
  stop: () => Promise<Blob>; // 16 kHz mono WAV
  cancel: () => void;
};

export async function startRecording(): Promise<Recording> {
  const stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1 } });
  const release = () => stream.getTracks().forEach((t) => t.stop()); // turns the browser's mic indicator off
  const chunks: Blob[] = [];
  let rec: MediaRecorder;
  try {
    rec = new MediaRecorder(stream);
    rec.ondataavailable = (e) => { if (e.data.size) chunks.push(e.data); };
    rec.start();
  } catch (e) {
    release();
    throw e;
  }
  const finished = new Promise<void>((resolve) => { rec.onstop = () => resolve(); });
  const halt = () => { if (rec.state !== "inactive") rec.stop(); };
  return {
    async stop() {
      halt();
      await finished;
      release();
      return toWav16k(new Blob(chunks, { type: rec.mimeType }));
    },
    cancel() { halt(); release(); chunks.length = 0; },
  };
}

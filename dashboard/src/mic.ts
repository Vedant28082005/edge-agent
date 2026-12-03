// Microphone -> 16 kHz mono 16-bit WAV, converted in the browser so the speech node needs no ffmpeg. The audio stays in
// memory: it is posted once to POST /voice and dropped (voice.tsx keeps the last clip for playback only when micDebug is set).

export const RATE = 16000;
export const MAX_SECONDS = 15; // recording stops by itself
export const SILENCE_PEAK = 0.01; // -40 dBFS [est]: a clip that never rises above this is not worth sending

// Highest absolute sample, 0..1 of full scale.
export function peakOf(samples: ArrayLike<number>): number {
  let peak = 0;
  for (let i = 0; i < samples.length; i++) {
    const a = Math.abs(samples[i]);
    if (a > peak) peak = a;
  }
  return Math.min(1, peak);
}

export const isSilent = (peak: number): boolean => !(peak > SILENCE_PEAK);

// Meter position 0..1 for a peak: decibels, -50 dBFS (empty) to 0 dBFS (full), so ordinary speech is clearly visible.
export function meterLevel(peak: number): number {
  if (!(peak > 0)) return 0;
  return Math.max(0, Math.min(1, (20 * Math.log10(peak) + 50) / 50));
}

export function describeCapture(c: { seconds: number; peak: number; rate: number }): string {
  const pct = c.peak > 0 && c.peak < 0.01 ? "<1" : String(Math.round(c.peak * 100));
  return `${c.seconds.toFixed(1)} s · peak ${pct}% · ${c.rate} Hz`;
}

export function micSupported(): boolean {
  return typeof navigator !== "undefined" && !!navigator.mediaDevices?.getUserMedia
    && typeof MediaRecorder !== "undefined" && typeof AudioContext !== "undefined" && typeof OfflineAudioContext !== "undefined";
}

// 16-bit PCM: -1 -> -32768, +1 -> 32767, rounded, clipped. The header states `rate`, which must be the rate of `samples`.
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
    v.setInt16(44 + i * 2, Math.round(s < 0 ? s * 0x8000 : s * 0x7fff), true);
  }
  return buf;
}

export type Capture = {
  wav: Blob; // 16 kHz mono 16-bit
  seconds: number;
  peak: number; // 0..1, of the samples in `wav`
  rate: number; // of `wav`
};

// Resamples what MediaRecorder produced to 16 kHz mono (the offline context resamples and mixes down).
export async function toCapture(recorded: Blob): Promise<Capture> {
  let samples = new Float32Array(0);
  let rate = RATE;
  if (recorded.size > 0) {
    const ctx = new AudioContext();
    try {
      const decoded = await ctx.decodeAudioData(await recorded.arrayBuffer());
      const off = new OfflineAudioContext(1, Math.max(1, Math.ceil(decoded.duration * RATE)), RATE);
      const src = off.createBufferSource();
      src.buffer = decoded;
      src.connect(off.destination);
      src.start();
      const out = await off.startRendering();
      samples = out.getChannelData(0);
      rate = out.sampleRate;
    } finally {
      void ctx.close();
    }
  }
  return { wav: new Blob([encodeWav(samples, rate)], { type: "audio/wav" }), seconds: samples.length / rate, peak: peakOf(samples), rate };
}

export type Recording = {
  device: string; // the input device's name, "" if the browser does not say
  level: () => number; // peak of the live signal right now, 0..1
  stop: () => Promise<Capture>;
  cancel: () => void;
};

export async function startRecording(): Promise<Recording> {
  const stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1 } });
  let meter: AudioContext | undefined;
  const release = () => {
    stream.getTracks().forEach((t) => t.stop()); // turns the browser's mic indicator off
    void meter?.close();
    meter = undefined;
  };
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

  // The live meter. Only a display: if it cannot be set up, recording and the silence check (on the clip) still work.
  let level = () => 0;
  try {
    meter = new AudioContext();
    const analyser = meter.createAnalyser();
    analyser.fftSize = 2048;
    meter.createMediaStreamSource(stream).connect(analyser);
    void meter.resume();
    const data = new Float32Array(analyser.fftSize);
    level = () => { analyser.getFloatTimeDomainData(data); return peakOf(data); };
  } catch { /* no meter */ }

  return {
    device: (stream.getAudioTracks()[0]?.label ?? "").slice(0, 80),
    level: () => level(),
    async stop() {
      halt();
      await finished;
      release();
      return toCapture(new Blob(chunks, { type: rec.mimeType }));
    },
    cancel() { halt(); release(); chunks.length = 0; },
  };
}

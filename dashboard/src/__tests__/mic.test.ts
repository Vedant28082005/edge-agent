import { vi } from "vitest";
import { describeCapture, encodeWav, isSilent, meterLevel, peakOf, SILENCE_PEAK, toCapture } from "../mic";

const view = (b: ArrayBuffer) => new DataView(b);
const str = (v: DataView, at: number) => String.fromCharCode(...[0, 1, 2, 3].map((i) => v.getUint8(at + i)));
const int16 = (v: DataView, i: number) => v.getInt16(44 + i * 2, true);

describe("level and silence", () => {
  it("takes the highest absolute sample, of either sign, at most 1", () => {
    expect(peakOf(new Float32Array(0))).toBe(0);
    expect(peakOf([0, 0.25, -0.5, 0.1])).toBe(0.5);
    expect(peakOf([1.7, -2])).toBe(1);
  });

  it("calls a clip silent only when it never rises above the threshold", () => {
    expect(isSilent(0)).toBe(true);
    expect(isSilent(SILENCE_PEAK)).toBe(true);
    expect(isSilent(SILENCE_PEAK * 1.5)).toBe(false);
    expect(isSilent(Number.NaN)).toBe(true);
    expect(isSilent(peakOf(new Float32Array(16000)))).toBe(true);                       // a muted microphone
    expect(isSilent(peakOf(Float32Array.from({ length: 16000 }, (_, i) => (i === 9000 ? -0.2 : 0))))).toBe(false);
  });

  it("maps a peak to a meter position in decibels, clipped to 0..1", () => {
    expect(meterLevel(0)).toBe(0);
    expect(meterLevel(0.001)).toBe(0);                                                  // -60 dBFS is under the scale
    expect(meterLevel(1)).toBe(1);
    expect(meterLevel(2)).toBe(1);
    expect(meterLevel(0.1)).toBeCloseTo(0.6, 5);                                        // -20 dBFS
    expect(meterLevel(0.2)).toBeGreaterThan(meterLevel(0.1));
  });

  it("describes a capture", () => {
    expect(describeCapture({ seconds: 2.14, peak: 0.253, rate: 16000 })).toBe("2.1 s · peak 25% · 16000 Hz");
    expect(describeCapture({ seconds: 0.5, peak: 0.004, rate: 16000 })).toBe("0.5 s · peak <1% · 16000 Hz");
    expect(describeCapture({ seconds: 0, peak: 0, rate: 16000 })).toBe("0.0 s · peak 0% · 16000 Hz");
  });
});

describe("WAV", () => {
  it("writes a 16-bit mono header that agrees with itself and states the rate of the data", () => {
    const v = view(encodeWav(new Float32Array(160), 16000));
    expect([str(v, 0), str(v, 8), str(v, 12), str(v, 36)]).toEqual(["RIFF", "WAVE", "fmt ", "data"]);
    expect([v.getUint32(4, true), v.getUint32(16, true), v.getUint16(20, true), v.getUint16(22, true)]).toEqual([36 + 320, 16, 1, 1]);
    expect([v.getUint32(24, true), v.getUint32(28, true), v.getUint16(32, true), v.getUint16(34, true)]).toEqual([16000, 32000, 2, 16]);
    expect([v.getUint32(40, true), v.byteLength]).toEqual([320, 44 + 320]);
    expect(view(encodeWav(new Float32Array(1), 48000)).getUint32(24, true)).toBe(48000);
  });

  it("scales to the full 16-bit range, rounds, and clips instead of wrapping around", () => {
    const v = view(encodeWav(new Float32Array([0, 1, -1, 2, -2, 0.5, -0.5, 0.99999])));
    expect(Array.from({ length: 8 }, (_, i) => int16(v, i))).toEqual([0, 32767, -32768, 32767, -32768, 16384, -16384, 32767]);
  });
});

describe("conversion of a recording", () => {
  afterEach(() => vi.unstubAllGlobals());

  // jsdom has no Web Audio: stand-ins for the two contexts. The real resampling is the browser's.
  function fakeAudio(duration: number, rendered: Float32Array, rate = 16000) {
    const made: number[][] = [];
    vi.stubGlobal("AudioContext", class {
      decodeAudioData = async () => ({ duration });
      close = async () => {};
    });
    vi.stubGlobal("OfflineAudioContext", class {
      destination = {};
      constructor(channels: number, length: number, sampleRate: number) { made.push([channels, length, sampleRate]); }
      createBufferSource = () => ({ connect() {}, start() {}, buffer: null });
      startRendering = async () => ({ getChannelData: () => rendered, sampleRate: rate });
    });
    return made;
  }
  const blob = { size: 3, arrayBuffer: async () => new ArrayBuffer(3) } as unknown as Blob;

  it("renders one 16 kHz channel and reports duration and peak of exactly what is uploaded", async () => {
    const made = fakeAudio(0.5, Float32Array.from({ length: 8000 }, (_, i) => (i === 7 ? -0.5 : 0)));
    const c = await toCapture(blob);
    expect(made).toEqual([[1, 8000, 16000]]);
    expect([c.seconds, c.peak, c.rate, c.wav.size, c.wav.type]).toEqual([0.5, 0.5, 16000, 44 + 16000, "audio/wav"]);
  });

  it("treats an empty recording as silent without trying to decode it", async () => {
    const c = await toCapture(new Blob([]));
    expect([c.seconds, c.peak, c.wav.size]).toEqual([0, 0, 44]);
    expect(isSilent(c.peak)).toBe(true);
  });
});

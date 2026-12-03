import { useEffect, useRef, useState, type CSSProperties } from "react";
import { apiForm } from "./api/client";
import { explain } from "./errors";
import { IconMic, IconStop } from "./icons";
import { describeCapture, isSilent, MAX_SECONDS, meterLevel, micSupported, startRecording, type Recording } from "./mic";

export const NO_SOUND = "No sound from the microphone. Check your browser's microphone permission and input device.";
export const NOT_RECOGNISED = "Nothing was heard. Try again."; // sound was captured, no speech in it

type Phase = "idle" | "listening" | "transcribing" | "done" | "error";

const debugOn = () => { try { return localStorage.getItem("micDebug") === "1"; } catch { return false; } };

// Speech to text: record, send to POST /voice, hand the transcript to `onText`. Nothing is sent to the assistant by itself.
// `button` goes in the composer row, `status` under it.
export function useVoiceInput(onText: (text: string) => void, onFinished: () => void) {
  const [phase, setPhase] = useState<Phase>("idle");
  const [error, setError] = useState<string | null>(null);
  const [info, setInfo] = useState(""); // duration, peak, sample rate of the last recording
  const [level, setLevel] = useState(0);
  const [seconds, setSeconds] = useState(0);
  const [clip, setClip] = useState<string | null>(null); // blob: URL, memory only, micDebug only
  const recording = useRef<Recording | null>(null);
  const starting = useRef(false);
  const alive = useRef(true);
  const tick = useRef<ReturnType<typeof setInterval> | undefined>(undefined);
  const limit = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const stopTimers = () => { clearInterval(tick.current); clearTimeout(limit.current); };

  useEffect(() => {
    alive.current = true;
    return () => { alive.current = false; stopTimers(); recording.current?.cancel(); recording.current = null; };
  }, []);
  useEffect(() => () => { if (clip) URL.revokeObjectURL(clip); }, [clip]);

  const fail = (message: string) => { setError(message); setPhase("error"); };

  const finish = async () => {
    const rec = recording.current;
    if (!rec) return;
    recording.current = null;
    stopTimers();
    setLevel(0);
    setPhase("transcribing");
    try {
      const c = await rec.stop();
      if (!alive.current) return;
      setInfo(describeCapture(c));
      console.debug("[mic] recorded", { seconds: c.seconds, peak: c.peak, sampleRate: c.rate, bytes: c.wav.size, device: rec.device });
      if (debugOn()) setClip(URL.createObjectURL(c.wav));
      if (isSilent(c.peak)) { fail(rec.device ? `${NO_SOUND} Input device: ${rec.device}` : NO_SOUND); return; }
      const form = new FormData();
      form.append("audio", c.wav, "speech.wav");
      const r = await apiForm<{ text: string }>("/voice", form);
      if (!alive.current) return;
      if (!r.text) { fail(NOT_RECOGNISED); return; }
      onText(r.text);
      setPhase("done");
    } catch (e) {
      if (alive.current) fail(explain(e));
    } finally {
      if (alive.current) onFinished();
    }
  };

  const start = async () => {
    if (starting.current) return; // a second click while the permission prompt is open
    starting.current = true;
    setError(null); setInfo(""); setClip(null); setSeconds(0); setPhase("idle");
    try {
      const rec = await startRecording();
      if (!alive.current) { rec.cancel(); return; }
      recording.current = rec;
      setPhase("listening");
      const from = Date.now();
      tick.current = setInterval(() => {
        setLevel(meterLevel(rec.level()));
        setSeconds(Math.min(MAX_SECONDS, Math.floor((Date.now() - from) / 1000)));
      }, 100);
      limit.current = setTimeout(() => void finish(), MAX_SECONDS * 1000);
    } catch {
      if (alive.current) fail("The microphone could not be used. Check the browser's permission.");
    } finally {
      starting.current = false;
    }
  };

  const listening = phase === "listening";
  const label = listening ? "Stop recording" : "Record speech";
  const button = micSupported() ? (
    <span className="mic-wrap" style={{ "--level": level } as CSSProperties}>
      {listening && (
        <>
          <span className="mic-ring" aria-hidden="true" />
          <span className="mic-bar" role="meter" aria-label="Microphone level" aria-valuemin={0} aria-valuemax={100}
            aria-valuenow={Math.round(level * 100)}><i /></span>
        </>
      )}
      <button type="button" className={`mic${listening ? " recording" : ""}`} onClick={() => void (listening ? finish() : start())}
        disabled={phase === "transcribing"} aria-pressed={listening} aria-label={label} title={label}>
        {listening ? <IconStop /> : <IconMic />}
      </button>
    </span>
  ) : null;

  const said = phase === "listening" ? "Listening…"
    : phase === "transcribing" ? `Transcribing…${info ? ` ${info}` : ""}`
    : phase === "done" ? `Done. Recorded ${info}`
    : phase === "error" && info ? `Recorded ${info}` : "";
  const status = button && (
    <div className="mic-line">
      <p className="mic-status">
        <span role="status" aria-live="polite" aria-label="Voice status">{said}</span>
        {listening && <span className="mic-elapsed"> {seconds} s of {MAX_SECONDS} s</span>}
      </p>
      {error && <p className="err" role="alert">{error}</p>}
      {clip && debugOn() && <label className="mic-playback">Play back <audio controls src={clip} /></label>}
    </div>
  );

  return { button, status };
}

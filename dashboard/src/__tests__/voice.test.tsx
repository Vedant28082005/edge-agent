import { act, screen, waitFor } from "@testing-library/react";
import { vi } from "vitest";
import { server } from "../test/server";
import { route } from "../test/contract";
import { baseRoutes } from "../test/fixtures";
import { openApp } from "./helpers";

// jsdom has no microphone: the recorder is replaced, everything after it (silence check, upload, states) is real.
const mic = vi.hoisted(() => ({ supported: true, cancelled: 0, stopped: 0, fail: false, peak: 0.25, live: 0.1, device: "USB Mic" }));
vi.mock("../mic", async (original) => {
  const real = await original<typeof import("../mic")>();
  return {
    ...real,
    micSupported: () => mic.supported,
    startRecording: async () => {
      if (mic.fail) throw new Error("denied");
      return {
        device: mic.device,
        level: () => mic.live,
        stop: async () => {
          mic.stopped += 1;
          return { wav: new Blob([real.encodeWav(new Float32Array(160))], { type: "audio/wav" }), seconds: 2.1, peak: mic.peak, rate: 16000 };
        },
        cancel: () => { mic.cancelled += 1; },
      };
    },
  };
});

const openChat = async (role: "admin" | "guest" = "admin") => {
  const r = await openApp(role);
  await r.user.click(screen.getAllByRole("button", { name: "Chat" })[0]);
  return r;
};
const status = () => screen.getByRole("status", { name: "Voice status" });
const box = () => screen.getByRole("textbox", { name: "Message" });
const record = () => screen.getByRole("button", { name: "Record speech" });
const stop = () => screen.getByRole("button", { name: "Stop recording" });
const heard = (text: string, count: { n: number } = { n: 0 }) =>
  route("post", "/voice", () => { count.n += 1; return { json: { audio_ref: "au_1", text } }; });

describe("voice input", () => {
  beforeEach(() => {
    Object.assign(mic, { supported: true, cancelled: 0, stopped: 0, fail: false, peak: 0.25, live: 0.1, device: "USB Mic" });
    vi.spyOn(console, "debug").mockImplementation(() => {});
  });
  afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); });

  it("puts the transcript in the box for the user to send, and sends nothing by itself", async () => {
    let posted: FormData | undefined;
    let chats = 0;
    server.use(
      route("post", "/voice", async ({ request }) => {
        posted = await request.formData();
        return { json: { audio_ref: "au_1", text: "turn on the bedroom light" } };
      }),
      route("post", "/chat", () => { chats += 1; return { headers: { "Content-Type": "text/event-stream" }, body: "" }; }),
      ...baseRoutes(),
    );
    const { user } = await openChat();
    expect(status()).toHaveTextContent("");
    expect(status()).toHaveAttribute("aria-live", "polite");
    await user.click(record());
    expect(status()).toHaveTextContent("Listening…");
    await user.click(stop());
    await waitFor(() => expect(box()).toHaveValue("turn on the bedroom light"));
    expect((posted?.get("audio") as File).type).toBe("audio/wav");
    expect(status()).toHaveTextContent("Done. Recorded 2.1 s · peak 25% · 16000 Hz");
    expect(console.debug).toHaveBeenCalledWith("[mic] recorded", expect.objectContaining({ seconds: 2.1, peak: 0.25, sampleRate: 16000 }));
    expect(screen.queryByRole("meter")).not.toBeInTheDocument();
    expect(chats).toBe(0);
  });

  it("shows the live input level and the seconds while listening, and stops by itself at 15 s", async () => {
    const posts = { n: 0 };
    server.use(heard("hello", posts), ...baseRoutes());
    const { user } = await openChat();
    vi.useFakeTimers({ shouldAdvanceTime: true });
    await user.click(record());
    const level = () => Number(screen.getByRole("meter", { name: "Microphone level" }).getAttribute("aria-valuenow"));
    await act(() => vi.advanceTimersByTimeAsync(200));
    expect(level()).toBe(60);                                                        // 0.1 = -20 dBFS
    mic.live = 0;
    await act(() => vi.advanceTimersByTimeAsync(200));
    expect(level()).toBe(0);                                                         // it follows the real signal
    await act(() => vi.advanceTimersByTimeAsync(3000));
    expect(screen.getByText("3 s of 15 s")).toBeInTheDocument();
    expect(status()).toHaveTextContent(/^Listening…$/);                              // the counter is not announced every second
    expect(mic.stopped).toBe(0);
    await act(() => vi.advanceTimersByTimeAsync(11_700));
    await waitFor(() => expect(box()).toHaveValue("hello"));
    expect([mic.stopped, posts.n]).toEqual([1, 1]);
    expect(record()).toBeEnabled();
  });

  it("does not upload silence, and names the input device", async () => {
    const posts = { n: 0 };
    mic.peak = 0.001;
    server.use(heard("should never be asked", posts), ...baseRoutes());
    const { user } = await openChat();
    await user.click(record());
    await user.click(stop());
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "No sound from the microphone. Check your browser's microphone permission and input device. Input device: USB Mic");
    expect(status()).toHaveTextContent("Recorded 2.1 s · peak <1% · 16000 Hz");
    expect(posts.n).toBe(0);
    expect(box()).toHaveValue("");
  });

  it("leaves the device name out when the browser does not give one", async () => {
    Object.assign(mic, { peak: 0, device: "" });
    server.use(...baseRoutes());
    const { user } = await openChat();
    await user.click(record());
    await user.click(stop());
    expect(await screen.findByRole("alert")).toHaveTextContent(/input device\.$/);
  });

  it("keeps a different message for sound with no recognised speech", async () => {
    server.use(heard(""), ...baseRoutes());
    const { user } = await openChat();
    await user.click(record());
    await user.click(stop());
    expect(await screen.findByRole("alert")).toHaveTextContent("Nothing was heard. Try again.");
    expect(screen.getByRole("alert")).not.toHaveTextContent("No sound");
  });

  it("shows why it failed and keeps what was typed", async () => {
    server.use(route("post", "/voice", () => ({ status: 502, json: { error: "vision_unavailable" } })), ...baseRoutes());
    const { user } = await openChat("guest");
    await user.type(box(), "hello");
    await user.click(record());
    await user.click(stop());
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(box()).toHaveValue("hello");
    expect(record()).toBeEnabled();
  });

  it("offers playback of the last clip only with micDebug set, from a blob URL in memory", async () => {
    const made = vi.fn(() => "blob:clip-1");
    const dropped = vi.fn();
    Object.assign(URL, { createObjectURL: made, revokeObjectURL: dropped });
    server.use(heard("hello"), ...baseRoutes());
    const { user } = await openChat();
    await user.click(record());
    await user.click(stop());
    await waitFor(() => expect(box()).toHaveValue("hello"));
    expect(screen.queryByText("Play back")).not.toBeInTheDocument();
    expect(made).not.toHaveBeenCalled();
    localStorage.setItem("micDebug", "1");
    await user.click(record());
    await user.click(stop());
    expect((await screen.findByText("Play back")).querySelector("audio")).toHaveAttribute("src", "blob:clip-1");
    expect(Object.values({ ...localStorage }).join()).not.toContain("blob:");
    await user.click(record());                                                      // a new recording drops the old clip
    expect(dropped).toHaveBeenCalledWith("blob:clip-1");
  });

  it("releases the microphone when the chat is left while listening", async () => {
    server.use(...baseRoutes());
    const { user } = await openChat();
    await user.click(record());
    await user.click(screen.getAllByRole("button", { name: "Devices" })[0]);
    expect(mic.cancelled).toBe(1);
  });

  it("explains a refused microphone", async () => {
    mic.fail = true;
    server.use(...baseRoutes());
    const { user } = await openChat();
    await user.click(record());
    expect(await screen.findByRole("alert")).toHaveTextContent("microphone");
  });

  it("has no button where the browser cannot record (for example plain http)", async () => {
    mic.supported = false;
    server.use(...baseRoutes());
    await openChat();
    expect(screen.queryByRole("button", { name: "Record speech" })).not.toBeInTheDocument();
    expect(screen.queryByRole("status", { name: "Voice status" })).not.toBeInTheDocument();
  });
});

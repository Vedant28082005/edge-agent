import { screen, waitFor } from "@testing-library/react";
import { vi } from "vitest";
import { server } from "../test/server";
import { route } from "../test/contract";
import { baseRoutes } from "../test/fixtures";
import { openApp } from "./helpers";

// jsdom has no microphone: the recorder is replaced, everything after it is real.
const mic = vi.hoisted(() => ({ supported: true, cancelled: 0, fail: false }));
vi.mock("../mic", async (original) => {
  const real = await original<typeof import("../mic")>();
  return {
    ...real,
    micSupported: () => mic.supported,
    startRecording: async () => {
      if (mic.fail) throw new Error("denied");
      return {
        stop: async () => new Blob([real.encodeWav(new Float32Array(160))], { type: "audio/wav" }),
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

describe("voice input", () => {
  beforeEach(() => { mic.supported = true; mic.cancelled = 0; mic.fail = false; });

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
    await user.click(screen.getByRole("button", { name: "Record speech" }));
    expect(screen.getByRole("status")).toHaveTextContent("Recording");
    await user.click(screen.getByRole("button", { name: "Stop recording" }));
    await waitFor(() => expect(screen.getByRole("textbox", { name: "Message" })).toHaveValue("turn on the bedroom light"));
    const audio = posted?.get("audio") as File;
    expect(audio.type).toBe("audio/wav");
    expect(chats).toBe(0);
  });

  it("shows why it failed and keeps what was typed", async () => {
    server.use(route("post", "/voice", () => ({ status: 502, json: { error: "vision_unavailable" } })), ...baseRoutes());
    const { user } = await openChat("guest");
    await user.type(screen.getByRole("textbox", { name: "Message" }), "hello");
    await user.click(screen.getByRole("button", { name: "Record speech" }));
    await user.click(screen.getByRole("button", { name: "Stop recording" }));
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Message" })).toHaveValue("hello");
    expect(screen.getByRole("button", { name: "Record speech" })).toBeEnabled();
  });

  it("explains a refused microphone", async () => {
    mic.fail = true;
    server.use(...baseRoutes());
    const { user } = await openChat();
    await user.click(screen.getByRole("button", { name: "Record speech" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("microphone");
  });

  it("has no button where the browser cannot record (for example plain http)", async () => {
    mic.supported = false;
    server.use(...baseRoutes());
    await openChat();
    expect(screen.queryByRole("button", { name: "Record speech" })).not.toBeInTheDocument();
  });

  it("encodes 16 kHz mono 16-bit WAV, which the speech node takes without ffmpeg", async () => {
    const { encodeWav } = await vi.importActual<typeof import("../mic")>("../mic");
    const v = new DataView(encodeWav(new Float32Array([0, 1, -1, 2])));
    const str = (at: number) => String.fromCharCode(...[0, 1, 2, 3].map((i) => v.getUint8(at + i)));
    expect([str(0), str(8), str(36)]).toEqual(["RIFF", "WAVE", "data"]);
    expect([v.getUint16(20, true), v.getUint16(22, true), v.getUint32(24, true), v.getUint16(34, true)]).toEqual([1, 1, 16000, 16]);
    expect(v.getUint32(40, true)).toBe(8);
    expect([v.getInt16(46, true), v.getInt16(48, true), v.getInt16(50, true)]).toEqual([32767, -32768, 32767]);
  });
});

// @vitest-environment jsdom
// SPDX-License-Identifier: MIT
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { VideoPlayer } from "./video-player";
import { parseTimelapses, type Timelapse } from "../lib/weather-api";
import catalog from "../fixtures/catalog.json";
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });
const published = (): Timelapse => parseTimelapses(catalog)!.items[0];
test("native controls never autoplay, one player, quality change preserves the playhead", () => {
  vi.stubGlobal("matchMedia", vi.fn(() => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() })));
  const ready = vi.spyOn(HTMLMediaElement.prototype, "readyState", "get").mockReturnValue(1);
  const load = vi.spyOn(HTMLMediaElement.prototype, "load").mockImplementation(() => {});
  const video = published();
  const view = render(<VideoPlayer video={video} />);
  const element = view.container.querySelector("video")!;
  expect(view.container.querySelectorAll("video")).toHaveLength(1);
  expect(element.hasAttribute("controls")).toBe(true); expect(element.hasAttribute("autoplay")).toBe(false);
  Object.defineProperty(element, "duration", { configurable: true, value: 60 });
  Object.defineProperty(element, "paused", { configurable: true, value: true });
  element.currentTime = 12.5;
  fireEvent.change(screen.getByLabelText("Playback quality"), { target: { value: "mobile" } });
  element.currentTime = 0; ready.mockReturnValue(0);
  fireEvent.change(screen.getByLabelText("Playback quality"), { target: { value: "native" } });
  ready.mockReturnValue(1); fireEvent.loadedMetadata(element);
  expect(element.currentTime).toBe(12.5);
  expect([...element.querySelectorAll("source")].map((source) => source.getAttribute("src"))).toEqual([video.renditions.find((item) => item.role === "native")!.asset.url]);
  expect(load).toHaveBeenCalledTimes(2);
  expect(screen.getByRole("link", { name: /Download native/ }).getAttribute("href")).toBe(video.native_download_url);
  expect(screen.getByRole("link", { name: /Sidecar JSON/ }).getAttribute("href")).toBe(video.sidecar!.url);
});
test("auto quality is selected once by the browser from <source> media queries; a viewport change never reloads", () => {
  const listen = vi.fn();
  vi.stubGlobal("matchMedia", vi.fn(() => ({ matches: true, addEventListener: listen, removeEventListener: vi.fn() })));
  const load = vi.spyOn(HTMLMediaElement.prototype, "load").mockImplementation(() => {});
  const video = published();
  const url = (role: string) => video.renditions.find((item) => item.role === role)!.asset.url;
  const view = render(<VideoPlayer video={video} />);
  const element = view.container.querySelector("video")!;
  expect(element.hasAttribute("src")).toBe(false);
  expect([...element.querySelectorAll("source")].map((source) => [source.getAttribute("src"), source.getAttribute("media")])).toEqual([[url("mobile"), "(max-width: 767px)"], [url("web"), null]]);
  expect(screen.getByRole("option", { name: "Auto (Mobile)" })).toBeTruthy();
  expect(listen).not.toHaveBeenCalled(); expect(load).not.toHaveBeenCalled();
});
test("seek requests apply once metadata is known and player time is reported, never mid-seek", () => {
  const ready = vi.spyOn(HTMLMediaElement.prototype, "readyState", "get").mockReturnValue(0);
  const onTime = vi.fn();
  const video = published();
  const view = render(<VideoPlayer video={video} seek={{ seconds: 13.6083, serial: 1 }} onTime={onTime} />);
  const element = view.container.querySelector("video")!;
  Object.defineProperty(element, "duration", { configurable: true, value: 60 });
  expect(element.currentTime).toBe(0);
  ready.mockReturnValue(1); fireEvent.loadedMetadata(element);
  expect(element.currentTime).toBeCloseTo(13.6083, 6);
  Object.defineProperty(element, "seeking", { configurable: true, value: true });
  fireEvent.timeUpdate(element); expect(onTime).not.toHaveBeenCalled();
  Object.defineProperty(element, "seeking", { configurable: true, value: false });
  fireEvent.seeked(element); expect(onTime).toHaveBeenCalledWith(element.currentTime);
  view.rerender(<VideoPlayer video={video} seek={{ seconds: 1.5, serial: 2 }} onTime={onTime} />);
  expect(element.currentTime).toBe(1.5);
});
test("a stale pre-seek report never moves time back; the sought position, a native seek or Play releases it (weather#276)", () => {
  vi.spyOn(HTMLMediaElement.prototype, "readyState", "get").mockReturnValue(1);
  const onTime = vi.fn();
  const video = published();
  const view = render(<VideoPlayer video={video} onTime={onTime} />);
  const element = view.container.querySelector("video")!;
  Object.defineProperty(element, "duration", { configurable: true, value: 60 });
  element.currentTime = 0.6083;
  view.rerender(<VideoPlayer video={video} seek={{ seconds: 0.6417, serial: 1, tolerance: 0.0093 }} onTime={onTime} />);
  expect(element.currentTime).toBeCloseTo(0.6417, 6);
  // WebKit can still read the previous position on a later event: that report is dropped.
  element.currentTime = 0.6083; fireEvent.timeUpdate(element); expect(onTime).not.toHaveBeenCalled();
  // The frame start of the sought frame is within half a frame: it counts as arrived.
  element.currentTime = 0.6334; fireEvent.seeked(element); expect(onTime).toHaveBeenLastCalledWith(0.6334);
  element.currentTime = 0.7; fireEvent.timeUpdate(element); expect(onTime).toHaveBeenLastCalledWith(0.7);
  // A native-controls seek elsewhere supersedes an outstanding target.
  view.rerender(<VideoPlayer video={video} seek={{ seconds: 5.0083, serial: 2, tolerance: 0.0093 }} onTime={onTime} />);
  element.currentTime = 30; fireEvent.seeking(element); fireEvent.seeked(element); expect(onTime).toHaveBeenLastCalledWith(30);
  // So does Play: from then on the presented frames are the truth.
  view.rerender(<VideoPlayer video={video} seek={{ seconds: 10.0083, serial: 3, tolerance: 0.0093 }} onTime={onTime} />);
  element.currentTime = 40; fireEvent.timeUpdate(element); expect(onTime).toHaveBeenLastCalledWith(30);
  fireEvent.play(element); fireEvent.timeUpdate(element); expect(onTime).toHaveBeenLastCalledWith(40);
});
test.each(["before", "after"])("a seek requested %s a quality switch survives it when no metadata was known yet", (order) => {
  const ready = vi.spyOn(HTMLMediaElement.prototype, "readyState", "get").mockReturnValue(0);
  vi.spyOn(HTMLMediaElement.prototype, "load").mockImplementation(() => {});
  const onTime = vi.fn(), video = published(), seek = { seconds: 13.6083, serial: 1, tolerance: 0.0093 };
  const view = render(<VideoPlayer video={video} seek={order === "before" ? seek : null} onTime={onTime} quality="auto" />);
  const element = view.container.querySelector("video")!;
  Object.defineProperty(element, "duration", { configurable: true, value: 60 });
  view.rerender(<VideoPlayer video={video} seek={order === "before" ? seek : null} onTime={onTime} quality="native" />);
  view.rerender(<VideoPlayer video={video} seek={seek} onTime={onTime} quality="native" />);
  // A report from the emptied player is not a position.
  fireEvent.timeUpdate(element); expect(onTime).not.toHaveBeenCalled();
  ready.mockReturnValue(1); fireEvent.loadedMetadata(element);
  expect(element.currentTime).toBeCloseTo(13.6083, 6);
  fireEvent.seeked(element); expect(onTime).toHaveBeenLastCalledWith(element.currentTime);
  // The seek is spent: a later switch keeps where the player is by then.
  element.currentTime = 20; fireEvent.seeking(element); fireEvent.seeked(element);
  view.rerender(<VideoPlayer video={video} seek={seek} onTime={onTime} quality="mobile" />);
  element.currentTime = 0; fireEvent.loadedMetadata(element);
  expect(element.currentTime).toBe(20);
});
test("a quality switch during a seek goes to the sought position, and playback resumes there", () => {
  vi.spyOn(HTMLMediaElement.prototype, "readyState", "get").mockReturnValue(1);
  vi.spyOn(HTMLMediaElement.prototype, "load").mockImplementation(() => {});
  const play = vi.spyOn(HTMLMediaElement.prototype, "play").mockResolvedValue();
  const onTime = vi.fn(), video = published(), seek = { seconds: 13.6083, serial: 1, tolerance: 0.0093 };
  const view = render(<VideoPlayer video={video} onTime={onTime} quality="auto" />);
  const element = view.container.querySelector("video")!;
  Object.defineProperty(element, "duration", { configurable: true, value: 60 });
  Object.defineProperty(element, "paused", { configurable: true, value: false });
  view.rerender(<VideoPlayer video={video} seek={seek} onTime={onTime} quality="auto" />);
  element.currentTime = 0.5; // the player still reads its old position
  Object.defineProperty(element, "seeking", { configurable: true, value: true });
  view.rerender(<VideoPlayer video={video} seek={seek} onTime={onTime} quality="native" />);
  Object.defineProperty(element, "seeking", { configurable: true, value: false });
  element.currentTime = 0; fireEvent.timeUpdate(element); expect(onTime).not.toHaveBeenCalled();
  expect(play).not.toHaveBeenCalled();
  fireEvent.loadedMetadata(element);
  expect(element.currentTime).toBeCloseTo(13.6083, 6); expect(play).toHaveBeenCalledOnce();
  // A film that already plays fires no second play event: its first report may be past the sought frame.
  element.currentTime = 13.7; fireEvent.seeked(element); expect(onTime).toHaveBeenLastCalledWith(13.7);
});
test("a partial-coverage recording plays with a visible coverage label", () => {
  const video = { ...published(), state: "partial" as const };
  const view = render(<VideoPlayer video={video} coverageLabel="Partial coverage · 62.5% of the source interval was captured; this recording has gaps." />);
  const element = view.container.querySelector("video")!;
  expect(element.getAttribute("poster")).toBe(video.poster!.url);
  expect(screen.getByText(/^Partial coverage · 62\.5% of the source interval was captured/)).toBeTruthy();
  expect(element.getAttribute("aria-describedby")).toContain("coverage-label");
  expect(screen.getByRole("link", { name: /Download native/ })).toBeTruthy();
});
test("a product missing its media set, withdrawn or unavailable exposes no player or poster", () => {
  for (const video of [{ ...published(), state: "partial" as const, poster: null }, { ...published(), state: "unavailable" as const }, { ...published(), withdrawn: true }, { ...published(), renditions: published().renditions.slice(1) }]) {
    const view = render(<VideoPlayer video={video} />);
    expect(view.container.querySelector("video, img")).toBeNull();
    expect(screen.getByText(/^No playable media/)).toBeTruthy();
    view.unmount();
  }
});
test("playing a recording pauses any other player", () => {
  const view = render(<><video data-testid="other" /><VideoPlayer video={published()} /></>);
  const other = screen.getByTestId("other") as HTMLVideoElement; other.pause = vi.fn();
  fireEvent.play(view.container.querySelectorAll("video")[1]); expect(other.pause).toHaveBeenCalledOnce();
});

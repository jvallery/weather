// SPDX-License-Identifier: MIT
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { playable, type Timelapse } from "../lib/weather-api";

/** A seek to player `seconds`. `tolerance` is how far (s) a player report may sit from it and still count
 * as the sought position: the controller passes half a frame's display window. */
export type SeekRequest = { seconds: number; serial: number; tolerance?: number };
type SeekTarget = { seconds: number; tolerance: number };
/** Half a frame's display window at 60 frames per second, and a millisecond for a player that rounds. */
const HALF_FRAME = 1 / 120 + 0.001;
type FrameCallback = (now: number, metadata: { mediaTime: number }) => void;
type FrameVideo = HTMLVideoElement & { requestVideoFrameCallback?: (callback: FrameCallback) => number; cancelVideoFrameCallback?: (handle: number) => void };
const MOBILE = "(max-width: 767px)";

export type Quality = "auto" | "web" | "mobile" | "native";
/** The rendition the browser's one-time <source> selection picks for "auto". */
function useAutoRole(): "web" | "mobile" {
  const [role, setRole] = useState<"web" | "mobile">("web");
  useEffect(() => { if (typeof window.matchMedia === "function" && window.matchMedia(MOBILE).matches) setRole("mobile"); }, []);
  return role;
}
const mib = (bytes: number) => `${(bytes / 1_048_576).toFixed(bytes < 10_485_760 ? 1 : 0)} MB`;

/** The recording's controls and files: coverage, quality, size, downloads and the moment link. */
export function PlayerPanel({ video, quality, onQuality, coverageLabel = null, moment = null }: { video: Timelapse; quality: Quality; onQuality: (quality: Quality) => void; coverageLabel?: string | null; moment?: string | null }) {
  const autoRole = useAutoRole();
  if (!playable(video)) return null;
  const rendition = video.renditions.find((item) => item.role === (quality === "auto" ? autoRole : quality))!;
  const native = video.renditions.find((item) => item.role === "native")!;
  return <div className="card player-panel"><div className="card-head"><h2>Playback</h2></div>
    {video.state === "partial" && <p id="coverage-label" className="small">{coverageLabel || "Partial coverage · this recording has gaps."}</p>}
    <div className="filters"><label htmlFor="quality">Playback quality<select id="quality" value={quality} onChange={(event) => onQuality(event.target.value as Quality)}><option value="auto">Auto ({autoRole === "mobile" ? "Mobile" : "Web"})</option><option value="web">Web</option><option value="mobile">Mobile</option><option value="native">Native</option></select></label></div>
    {rendition.asset.width && rendition.asset.height && <p className="small">{rendition.asset.width} × {rendition.asset.height} · H.264 · 60 fps · {(video.allocated_frames / 60).toFixed(0)} s</p>}
    <div className="player-links">
      {moment && <a href={moment}>Link to this moment</a>}
      <a href={video.native_download_url!} download>Download native ({native.asset.width && native.asset.height ? `${native.asset.width} × ${native.asset.height}, ` : ""}{mib(native.asset.bytes)})</a>
      <a href={`/api/v1/timelapses/${video.video_id}`}>Catalog metadata JSON</a>
      {video.sidecar && <a href={video.sidecar.url}>Sidecar JSON · time map and coverage</a>}
    </div>
  </div>;
}

/**
 * Native playback. The route controller owns time: it sends seek requests and receives player
 * time (per presented frame while playing, and on every seek), so this component never maps time.
 * With a `quality` prop the controls live elsewhere (PlayerPanel); without one it renders its own.
 */
export function VideoPlayer({ video, seek = null, onTime, coverageLabel = null, quality: controlled }: { video: Timelapse; seek?: SeekRequest | null; onTime?: (seconds: number) => void; coverageLabel?: string | null; quality?: Quality }) {
  const player = useRef<FrameVideo>(null);
  // Playback to take up again once the rendition a quality switch loads has its metadata.
  const resume = useRef(false);
  const report = useRef(onTime);
  useEffect(() => { report.current = onTime; }, [onTime]);
  // Where the player goes once metadata is known: a seek requested before that, or the place a quality
  // switch keeps, whichever came last. A seek with metadata known moves the player at once.
  // The seek is applied in the same commit as the request (a layout effect), so no player report can
  // run between the controller moving its cursor and the player starting the seek.
  const pendingSeek = useRef<SeekTarget | null>(null);
  // The position the player was last sent to, until it reports that position. A report elsewhere is a
  // stale pre-seek position (WebKit can deliver one after the next seek is requested) and is dropped, so
  // it cannot pull the cursor back (weather#276). Another seek (native controls) or Play supersedes it.
  const target = useRef<SeekTarget | null>(null);
  const apply = (element: HTMLVideoElement, request: SeekTarget) => {
    const seconds = Math.min(request.seconds, Math.max(0, element.duration - 0.001));
    target.current = { seconds, tolerance: request.tolerance };
    element.currentTime = seconds;
  };
  useLayoutEffect(() => {
    if (seek === null) return;
    const element = player.current, request = { seconds: seek.seconds, tolerance: seek.tolerance ?? 0.001 };
    if (element && element.readyState >= 1) { apply(element, request); pendingSeek.current = null; }
    else pendingSeek.current = request;
  }, [seek]);
  const deliver = (seconds: number) => {
    // Without metadata the player is at zero, which is no position while it has somewhere to go.
    if (pendingSeek.current) return;
    const sought = target.current;
    if (sought) { if (Math.abs(seconds - sought.seconds) > sought.tolerance) return; target.current = null; }
    report.current?.(seconds);
  };
  const [own, setOwn] = useState<Quality>("auto");
  const quality = controlled ?? own;
  // Auto quality is chosen once, natively, by the browser's resource selection over <source> media
  // queries (server and client render the same markup, and it works without JavaScript). A later
  // viewport change never swaps media: a post-hydration swap downloaded both renditions on phones.
  // <source> children are not re-selected on their own, so only a quality change reloads; the
  // playhead (or the place it is still on its way to) is kept across it.
  const selected = useRef(quality);
  useEffect(() => {
    if (selected.current === quality) return;
    selected.current = quality;
    const element = player.current;
    if (!element) return;
    // load() pauses the player, so a second switch before metadata must not forget that it was playing.
    resume.current = !element.paused || (element.readyState < 1 && resume.current);
    pendingSeek.current ??= (element.seeking ? target.current : null) ?? { seconds: element.currentTime, tolerance: HALF_FRAME };
    element.load();
  }, [quality]);
  // While playing, report each presented frame's media time (timeupdate is only ~4 Hz).
  const frameLoop = useRef<number | null>(null);
  const stopLoop = () => { const element = player.current; if (frameLoop.current !== null && element?.cancelVideoFrameCallback) element.cancelVideoFrameCallback(frameLoop.current); frameLoop.current = null; };
  const startLoop = () => {
    const element = player.current;
    if (!element?.requestVideoFrameCallback) return;
    stopLoop();
    const step: FrameCallback = (_now, metadata) => { if (!element.seeking) deliver(metadata.mediaTime); frameLoop.current = element.paused ? null : element.requestVideoFrameCallback!(step); };
    frameLoop.current = element.requestVideoFrameCallback(step);
  };
  useEffect(() => stopLoop, []);
  const [resumeMessage, setResumeMessage] = useState("");
  if (!playable(video)) return <p>No playable media · {video.reason || video.state}. Source times remain available.</p>;
  const source = (item: string) => video.renditions.find((entry) => entry.role === item)!.asset.url;
  const sources = quality === "auto" ? [{ role: "mobile", media: MOBILE }, { role: "web", media: undefined }] : [{ role: quality, media: undefined }];
  // A report taken mid-seek would carry the old position; the seeked event reports the new one.
  const time = () => { const element = player.current; if (element && !element.seeking) deliver(element.currentTime); };
  // A seek that is not ours (the native controls) replaces the outstanding target.
  const seeking = () => { const element = player.current, sought = target.current; if (element && sought && Math.abs(element.currentTime - sought.seconds) > sought.tolerance) target.current = null; };
  return <section aria-labelledby="playback-title" className="player"><h2 id="playback-title" className="screen-reader">Recording</h2>
    <p id="playback-note" className="screen-reader">Silent, accelerated weather recording at 60 frames per second. Source times follow.</p>
    <video ref={player} aria-describedby={video.state === "partial" ? "playback-note coverage-label" : "playback-note"} controls muted playsInline preload="metadata" poster={video.poster!.url}
      onPlay={(event) => { target.current = null; document.querySelectorAll("video").forEach((other) => { if (other !== event.currentTarget) other.pause(); }); startLoop(); }}
      onPause={() => { stopLoop(); time(); }} onSeeking={seeking} onSeeked={time} onTimeUpdate={time} onEnded={time}
      onLoadedMetadata={() => {
        const element = player.current;
        if (!element) return;
        if (pendingSeek.current) { apply(element, pendingSeek.current); pendingSeek.current = null; }
        if (resume.current) void element.play().catch(() => setResumeMessage("Press Play to resume at the same point."));
        resume.current = false;
        // As with Play: a playing film's first report may already be past the sought frame.
        if (!element.paused) target.current = null;
      }}>
      {sources.map((item) => <source key={item.role} src={source(item.role)} media={item.media} />)}
      Your browser cannot play this recording. Use the native download.
    </video>
    {resumeMessage && <p>{resumeMessage}</p>}
    {controlled === undefined && <PlayerPanel video={video} quality={own} onQuality={setOwn} coverageLabel={coverageLabel} />}
  </section>;
}

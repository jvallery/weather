// @vitest-environment jsdom
// SPDX-License-Identifier: MIT
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { renderToString } from "react-dom/server";
import { afterEach, expect, test, vi } from "vitest";
import EditorRoute, { Editor } from "./editor";
import { buildPatch, draftAfterSave, draftFrom, reloadDraft, posterCandidates, type Subject } from "../lib/operator-api";
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

const VIDEO = "11111111-2222-4333-8444-555555555555";
const subject: Subject = {
  subject_id: VIDEO, kind: "video", revision: 3, updated_at: "2026-10-24T18:00:00Z",
  video: { camera: "skycam_east", cycle_date: "2026-10-24", segment: "daytime", start: "2026-10-24T13:00:00Z", end: "2026-10-25T00:00:00Z", state: "published", withdrawn: false,
    frames: 3600, web_url: "/media/web-asset", poster: { frame: null, published: false, url: "/media/poster-asset" } },
  description: { human: "PRIVATE-HUMAN-DRAFT clouds", active: true, stale: false, effective: "PRIVATE-HUMAN-DRAFT clouds", automated: "AI text", bound: { media_sha256: "a".repeat(64), evidence_hash: "b".repeat(64) }, current: { media_sha256: "a".repeat(64), evidence_hash: "b".repeat(64) } },
  event: null, tags: [{ tag: "snow", visibility: "public" }, { tag: "PRIVATE-TAG".toLowerCase(), visibility: "private" }],
  favorite: false, note: "PRIVATE-NOTE", audit: [{ action: "edit", actor: "jason", recorded_at: "2026-10-24T18:00:00Z", reason: "fix", old_revision: 2, new_revision: 3 }],
};
const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": status < 300 ? "application/json" : "application/problem+json" } });

function server(handler?: (url: string, init?: RequestInit) => Response | undefined) {
  return vi.fn(async (url: string, init?: RequestInit) => {
    const custom = handler?.(url, init);
    if (custom) return custom;
    if (url === "/api/v1/operator/session") return json(200, { username: "jason" });
    if (url.startsWith("/api/v1/timelapses")) return json(200, { generated_at: "2026-10-24T18:00:00Z", items: [], next_cursor: null });
    if (url.startsWith("/api/v1/events")) return json(200, { generated_at: "2026-10-24T18:00:00Z", items: [], next_cursor: null });
    if (url === `/api/v1/operator/subjects/${VIDEO}` && (!init?.method || init.method === "GET")) return json(200, subject);
    return json(500, { code: "unexpected", message: "unexpected" });
  });
}

async function open(fetcher: ReturnType<typeof server>) {
  await act(async () => { render(<Editor fetcher={fetcher} />); });
  fireEvent.change(screen.getByLabelText("Video or event ID"), { target: { value: VIDEO } });
  await act(async () => { fireEvent.click(screen.getByText("Open")); });
  await screen.findByText(/Editorial revision 3/);
}
const patches = (fetcher: ReturnType<typeof server>) => fetcher.mock.calls.filter(([, init]) => init?.method === "PATCH");

test("the server render is a static shell: no fetch, no private data", () => {
  const fetcher = vi.fn();
  vi.stubGlobal("fetch", fetcher);
  const html = renderToString(<EditorRoute />);
  expect(html).toContain("Loading the editor");
  expect(html).not.toMatch(/PRIVATE|jason|operator\/subjects/);
  expect(fetcher).not.toHaveBeenCalled();
});

test("a PATCH carries expected_revision, the reason and only the changed fields", async () => {
  const fetcher = server((url, init) => init?.method === "PATCH" ? json(200, { ...subject, revision: 4, favorite: true }) : undefined);
  await open(fetcher);
  fireEvent.click(screen.getByLabelText("Favorite"));
  fireEvent.change(screen.getByLabelText(/Reason for this change/), { target: { value: "Marked as a favorite" } });
  await act(async () => { fireEvent.click(screen.getByText("Save")); });
  const [[url, init]] = patches(fetcher);
  expect(url).toBe(`/api/v1/operator/subjects/${VIDEO}`);
  expect(init?.credentials).toBe("same-origin");
  expect(JSON.parse(String(init?.body))).toEqual({ expected_revision: 3, reason: "Marked as a favorite", changes: { favorite: true } });
  expect(await screen.findByText(/Saved\. Editorial revision 4/)).toBeTruthy();
});

test("a 409 is shown once, never retried, and the draft is kept", async () => {
  let reads = 0;
  const fetcher = server((url, init) => {
    if (init?.method === "PATCH") return json(409, { code: "revision_conflict", message: "The subject changed; reload it.", current_revision: 4 });
    if (url.endsWith(VIDEO) && ++reads > 1) return json(200, { ...subject, revision: 4, favorite: true, note: "Updated", tags: [] });
  });
  await open(fetcher);
  fireEvent.change(screen.getByLabelText(/Human description/), { target: { value: "Fog lifting by noon." } });
  fireEvent.change(screen.getByLabelText(/Reason for this change/), { target: { value: "Correct the AI" } });
  await act(async () => { fireEvent.click(screen.getByText("Save")); });
  await screen.findByText("The subject changed; reload it.");
  await new Promise((resolve) => setTimeout(resolve, 50));
  expect(patches(fetcher)).toHaveLength(1);
  expect((screen.getByLabelText(/Human description/) as HTMLTextAreaElement).value).toBe("Fog lifting by noon.");
  await act(async () => { fireEvent.click(screen.getByText("Reload the subject and keep my draft")); });
  expect(patches(fetcher)).toHaveLength(1);
  await act(async () => { fireEvent.click(screen.getByText("Save")); });
  expect(JSON.parse(String(patches(fetcher)[1][1]?.body))).toEqual({
    expected_revision: 4, expected_evidence: subject.description!.current, reason: "Correct the AI", changes: { description: "Fog lifting by noon." },
  });
});

test("a stale human revision shows old and new evidence and an explicit rebase", async () => {
  const stale: Subject = { ...subject, description: { ...subject.description!, active: false, stale: true, effective: "AI text", current: { media_sha256: "c".repeat(64), evidence_hash: "d".repeat(64) } } };
  const fetcher = server((url, init) => {
    if (init?.method === "PATCH") return json(200, { ...stale, revision: 4 });
    if (url === `/api/v1/operator/subjects/${VIDEO}`) return json(200, stale);
    return undefined;
  });
  await open(fetcher);
  expect(screen.getByText(/media or evidence changed/)).toBeTruthy();
  expect(screen.getByText("a".repeat(16))).toBeTruthy();
  expect(screen.getByText("c".repeat(16))).toBeTruthy();
  fireEvent.change(screen.getByLabelText(/Reason for this change/), { target: { value: "Still accurate" } });
  await act(async () => { fireEvent.click(screen.getByText("Rebase onto the current evidence and save")); });
  expect(JSON.parse(String(patches(fetcher)[0][1]?.body)).changes).toEqual({ rebase: true });
});

test("blank or over-long text is blocked client-side and never truncated", () => {
  const draft = { ...draftFrom(subject), reason: "why" };
  for (const description of ["   ", "x".repeat(8001)]) {
    const { body, errors } = buildPatch(subject, { ...draft, description });
    expect(body).toBeNull();
    expect(errors.join(" ")).toMatch(/blank|limit is 8,000/);
  }
  const exact = "x".repeat(8000);
  expect(buildPatch(subject, { ...draft, description: exact }).body?.changes.description).toBe(exact);
  expect(buildPatch(subject, { ...draft, clearDescription: true }).body?.changes).toEqual({ description: null });
  expect(buildPatch(subject, { ...draft, clearNote: true }).body?.changes).toEqual({ note: null });
  expect(buildPatch(subject, { ...draft, reason: "" }).body).toBeNull();
  expect(buildPatch(subject, draft).errors).toEqual(["Nothing changed."]);
});

test("an event correction sends only the event fields", () => {
  const event: Subject = {
    ...subject, kind: "event", video: null, description: null, tags: [], note: null,
    event: { kind: "manual", origin: "manual", basis: "visual", camera: null, start: "2026-10-24T18:00:00Z", end: "2026-10-24T19:00:00Z", current: { revision: 2, label: "Hail", visibility: "public", withdrawal_reason: null, author_kind: "operator", evidence_hash: "e".repeat(64) }, human: null, stale: false },
  };
  const draft = { ...draftFrom(event), reason: "Duplicate", visibility: "withdrawn" as const };
  expect(buildPatch(event, draft).body).toEqual({ expected_revision: 3, expected_evidence: 2, reason: "Duplicate", changes: { event: { visibility: "withdrawn" } } });
});

test("401 and 403 are explained without retrying", async () => {
  const fetcher = server((url) => url === "/api/v1/operator/session" ? json(403, { code: "forbidden", message: "Not an allowlisted operator." }) : undefined);
  await act(async () => { render(<Editor fetcher={fetcher} />); });
  expect(await screen.findByText("This account is not on the editor allowlist.")).toBeTruthy();
  expect(fetcher.mock.calls.filter(([url]) => url === "/api/v1/operator/session")).toHaveLength(1);
});

test("the editor route is case-sensitive, so /EDITOR never renders it outside forward-auth", async () => {
  const { matchRoutes } = await import("react-router");
  const routes = (await import("../routes")).default;
  const editor = routes.find((entry) => entry.path === "editor");
  expect(editor?.caseSensitive).toBe(true);
  const objects = routes.map((entry) => ({ path: entry.path, index: entry.index, caseSensitive: entry.caseSensitive, id: entry.file }));
  expect(matchRoutes(objects as never, "/editor")?.[0]?.route.id).toBe("routes/editor.tsx");
  for (const path of ["/EDITOR", "/Editor"]) expect(matchRoutes(objects as never, path)?.[0]?.route.id).not.toBe("routes/editor.tsx");
});

test("a poster choice sends only the frame; it is never cleared and must lie inside the video (#78)", () => {
  const draft = { ...draftFrom(subject), reason: "Better clouds", posterFrame: 1800 };
  expect(buildPatch(subject, draft).body).toEqual({ expected_revision: 3, reason: "Better clouds", changes: { poster: { frame: 1800 } } });
  expect(buildPatch(subject, { ...draft, posterFrame: 3600 }).errors).toEqual(["The poster frame is outside the video."]);
  // Unchanged or unset sends nothing.
  expect(buildPatch(subject, { ...draft, posterFrame: null }).errors).toEqual(["Nothing changed."]);
  const chosen = { ...subject, video: { ...subject.video!, poster: { frame: 1800, published: true, url: "/media/p" } } };
  expect(buildPatch(chosen, { ...draftFrom(chosen), reason: "same" }).errors).toEqual(["Nothing changed."]);
});

test("poster candidates are evenly spaced frames inside the video plus the current choice", () => {
  expect(posterCandidates(3600, null)).toEqual([150, 450, 750, 1050, 1350, 1650, 1950, 2250, 2550, 2850, 3150, 3450]);
  expect(posterCandidates(3600, 7)).toContain(7);
  expect(posterCandidates(3, null)).toEqual([0, 1, 2]);
  expect(posterCandidates(0, null)).toEqual([]);
});

test("the poster picker selects a candidate, previews it and saves only the frame", async () => {
  const fetcher = server((url, init) => url === `/api/v1/operator/subjects/${VIDEO}` && init?.method === "PATCH"
    ? json(200, { ...subject, revision: 4, video: { ...subject.video!, poster: { frame: 1650, published: false, url: "/media/poster-asset" } } }) : undefined);
  vi.stubGlobal("fetch", fetcher);
  await open(fetcher);
  expect(screen.getByText(/Automatic poster/)).toBeTruthy();
  const group = screen.getByRole("radiogroup", { name: "Poster frame" });
  expect(group.querySelectorAll("input[type=radio]")).toHaveLength(12);
  fireEvent.click(screen.getByLabelText(/^Frame 1650 /));
  fireEvent.change(screen.getByLabelText(/Reason for this change/), { target: { value: "Sunrise colour" } });
  await act(async () => { fireEvent.click(screen.getByText("Save")); });
  const [[, init]] = patches(fetcher);
  expect(JSON.parse(String(init?.body))).toEqual({ expected_revision: 3, reason: "Sunrise colour", changes: { poster: { frame: 1650 } } });
  expect(await screen.findByText(/frame 1650 .* is being published/)).toBeTruthy();
});


test("reloading keeps other editors' tag changes alongside local additions and removals", () => {
  const draft = draftFrom(subject);
  draft.tags = [draft.tags[0], { tag: "fog", visibility: "public" }];
  const latest: Subject = { ...subject, tags: [
    { tag: "snow", visibility: "private" }, subject.tags[1], { tag: "rain", visibility: "public" },
  ] };
  expect(reloadDraft(subject, draft, latest).tags).toEqual([
    latest.tags[0], latest.tags[2], draft.tags[1],
  ]);
});

const OTHER = "22222222-2222-4333-8444-555555555555";
const pick = async (id: string) => {
  fireEvent.change(screen.getByLabelText("Video or event ID"), { target: { value: id } });
  await act(async () => { fireEvent.click(screen.getByText("Open")); });
};
const other = (url: string) => url === `/api/v1/operator/subjects/${OTHER}` ? json(200, { ...subject, subject_id: OTHER, revision: 9 }) : undefined;

test("opening another subject asks before an unsaved draft is dropped", async () => {
  const confirm = vi.fn().mockReturnValueOnce(false).mockReturnValueOnce(true);
  vi.stubGlobal("confirm", confirm);
  await open(server(other));
  fireEvent.change(screen.getByLabelText(/Human description/), { target: { value: "Fog lifting." } });
  await pick(OTHER);
  expect(confirm).toHaveBeenCalledTimes(1);
  expect((screen.getByLabelText(/Human description/) as HTMLTextAreaElement).value).toBe("Fog lifting.");
  expect(screen.getByText(/Editorial revision 3/)).toBeTruthy();
  await pick(OTHER);
  expect(screen.getByText(/Editorial revision 9/)).toBeTruthy();
  // Nothing unsaved: no question.
  await pick(VIDEO);
  expect(confirm).toHaveBeenCalledTimes(2);
  expect(screen.getByText(/Editorial revision 3/)).toBeTruthy();
});

const fillEvent = () => {
  for (const [name, value] of [[/^Label$/, "Hail"], [/^Start/, "2026-10-24T18:00:00Z"], [/^End/, "2026-10-24T19:00:00Z"], [/^Reason \(required/, "Seen"]] as const) fireEvent.change(screen.getByLabelText(name), { target: { value } });
};
const createEvent = () => act(async () => { fireEvent.click(screen.getByText("Create manual event")); });

test("a manual event keeps its request ID until it is stored or the form is cleared", async () => {
  const answers = [() => { throw new TypeError("lost"); }, () => json(503, { code: "unavailable", message: "later" }), () => json(201, { ...subject, subject_id: OTHER, revision: 1 }), () => json(422, { code: "invalid_change", message: "Refused by the server" }), () => json(201, { ...subject, subject_id: OTHER, revision: 1 }), () => json(503, { code: "unavailable", message: "later" }), () => json(503, { code: "unavailable", message: "later" })];
  const sent: string[] = [];
  const fetcher = server((_url, init) => { if (init?.method !== "POST") return undefined; sent.push(JSON.parse(String(init.body)).request_id); return answers[sent.length - 1](); });
  await act(async () => { render(<Editor fetcher={fetcher} />); });
  fillEvent(); await createEvent(); await createEvent(); await createEvent();
  expect(sent[0]).toMatch(/^[0-9a-f]{8}-/);
  expect(new Set(sent).size).toBe(1);
  expect((screen.getByLabelText(/^Reason \(required/) as HTMLTextAreaElement).value).toBe("");
  fireEvent.change(screen.getAllByLabelText(/^Start/)[0], { target: { value: "" } });
  fillEvent(); await createEvent();
  expect(screen.getByText("Refused by the server")).toBeTruthy();
  // An earlier try may be stored although its answer was lost, so a refusal keeps the ID.
  await createEvent();
  expect(sent).toHaveLength(5);
  expect(new Set(sent).size).toBe(2);
  fillEvent(); await createEvent();
  expect(new Set(sent).size).toBe(3);
  fireEvent.click(screen.getByText("Clear the form"));
  fillEvent(); await createEvent();
  expect(new Set(sent).size).toBe(4);
});

test("a created manual event leaves another subject's unsaved draft open", async () => {
  await open(server((_url, init) => init?.method === "POST" ? json(201, { ...subject, subject_id: OTHER, revision: 1 }) : undefined));
  fireEvent.change(screen.getByLabelText(/Human description/), { target: { value: "Fog lifting." } });
  fillEvent(); await createEvent();
  expect(screen.getByText(/Manual event created\. Your unsaved draft is still open/)).toBeTruthy();
  expect((screen.getByLabelText(/Human description/) as HTMLTextAreaElement).value).toBe("Fog lifting.");
  expect((screen.getByLabelText("Video or event ID") as HTMLInputElement).value).toBe(OTHER);
});

test("an evidence conflict keeps the draft and requires a fresh comparison before rebase", async () => {
  const current = { media_sha256: "c".repeat(64), evidence_hash: "d".repeat(64) };
  let reads = 0;
  const fetcher = server((url, init) => {
    if (init?.method === "PATCH") return json(409, { code: "rebase_required", message: "Review the evidence." });
    if (url.endsWith(VIDEO) && ++reads > 1) return json(200, { ...subject, description: { ...subject.description, active: false, stale: true, current } });
  });
  await open(fetcher);
  fireEvent.change(screen.getByLabelText(/Human description/), { target: { value: "Thin fog" } });
  fireEvent.change(screen.getByLabelText(/Reason for this change/), { target: { value: "Reviewed" } });
  await act(async () => { fireEvent.click(screen.getByText("Save")); });
  expect(screen.queryByText(/Rebase onto/)).toBeNull();
  await act(async () => { fireEvent.click(screen.getByText("Reload the subject and keep my draft")); });
  expect(screen.getByText("d".repeat(16))).toBeTruthy();
  expect(patches(fetcher)).toHaveLength(1);
  await act(async () => { fireEvent.click(screen.getByText(/Rebase onto/)); });
  expect(JSON.parse(String(patches(fetcher)[1][1]?.body))).toMatchObject({
    expected_evidence: current, changes: { description: "Thin fog", rebase: true },
  });
});

/** A server whose answer to one method waits until the test gives it. */
function slow(method: string, answer: () => Response, more?: (url: string) => Response | undefined) {
  let give = () => {};
  const waiting = new Promise<void>((resolve) => { give = resolve; });
  const quick = server((url) => more?.(url));
  const fetcher = vi.fn(async (url: string, init?: RequestInit) => { if (init?.method !== method) return quick(url, init); await waiting; return answer(); });
  return { fetcher, answer: () => act(async () => { give(); }) };
}
const field = (name: RegExp | string) => screen.getByLabelText(name) as HTMLTextAreaElement;
const type = (name: RegExp | string, value: string) => fireEvent.change(field(name), { target: { value } });

test("text typed during a slow save stays and is still unsaved", async () => {
  const confirm = vi.fn().mockReturnValue(false);
  vi.stubGlobal("confirm", confirm);
  const saved = { ...subject, revision: 4, description: { ...subject.description!, human: "Fog." }, favorite: true };
  const { fetcher, answer } = slow("PATCH", () => json(200, saved), other);
  await open(fetcher);
  type(/Human description/, "Fog."); type(/Reason for this change/, "Correct the AI");
  fireEvent.click(screen.getByLabelText("Favorite"));
  await act(async () => { fireEvent.click(screen.getByText("Save")); });
  type(/Human description/, "Fog. It lifted by noon.");
  await answer();
  expect(field(/Human description/).value).toBe("Fog. It lifted by noon.");
  expect(screen.getByText(/Saved\. Editorial revision 4\. What you changed during the save is still here and not saved yet\./)).toBeTruthy();
  // What was sent is stored: its reason is used up, and the favorite is no edit any more.
  expect(field(/Reason for this change/).value).toBe("");
  await pick(OTHER);
  expect(confirm).toHaveBeenCalledTimes(1);
  type(/Reason for this change/, "More");
  await act(async () => { fireEvent.click(screen.getByText("Save")); });
  expect(JSON.parse(String(patches(fetcher)[1][1]?.body))).toMatchObject({ expected_revision: 4, reason: "More", changes: { description: "Fog. It lifted by noon." } });
  expect(JSON.parse(String(patches(fetcher)[1][1]?.body)).changes).not.toHaveProperty("favorite");
});

test("a save that ends after another subject was opened leaves that subject and its text alone", async () => {
  vi.stubGlobal("confirm", vi.fn().mockReturnValue(true));
  const { fetcher, answer } = slow("PATCH", () => json(200, { ...subject, revision: 4, note: "Sent" }), other);
  await open(fetcher);
  type(/Private note/, "Sent"); type(/Reason for this change/, "Why");
  await act(async () => { fireEvent.click(screen.getByText("Save")); });
  await pick(OTHER);
  type(/Private note/, "For the other one");
  await answer();
  expect(screen.getByText(`${VIDEO}: Saved. Editorial revision 4.`)).toBeTruthy();
  expect(screen.getByText(OTHER)).toBeTruthy();
  expect(field(/Private note/).value).toBe("For the other one");
});

test("taking back a clear during its save wants the text again", () => {
  const sent = { ...draftFrom(subject), clearDescription: true, clearNote: true, reason: "Wrong" };
  const saved: Subject = { ...subject, revision: 4, note: null, description: { ...subject.description!, human: null } };
  expect(draftAfterSave(sent, sent, saved)).toEqual(draftFrom(saved));
  expect(draftAfterSave(sent, { ...sent, clearDescription: false, clearNote: false }, saved)).toEqual({ ...draftFrom(saved), description: subject.description!.human, note: subject.note });
});

test("text typed into the manual event form during a slow save stays", async () => {
  const { fetcher, answer } = slow("POST", () => json(201, { ...subject, subject_id: OTHER, revision: 1 }));
  await act(async () => { render(<Editor fetcher={fetcher} />); });
  fillEvent(); await createEvent();
  type(/^Reason \(required/, "Seen from the yard");
  await answer();
  expect(field(/^Reason \(required/).value).toBe("Seen from the yard");
  expect(field(/^Start \(UTC/).value).toBe("");
  expect(screen.getByText(/It is not part of the stored event/)).toBeTruthy();
  fireEvent.click(screen.getByText("Clear the form"));
  expect(field(/^Reason \(required/).value).toBe("");
  expect(screen.queryByText(/It is not part of the stored event/)).toBeNull();
});

test("a save refused after another subject was opened does not block that subject", async () => {
  vi.stubGlobal("confirm", vi.fn().mockReturnValue(true));
  const { fetcher, answer } = slow("PATCH", () => json(409, { code: "revision_conflict", message: "The subject changed; reload it." }), other);
  await open(fetcher);
  type(/Private note/, "Sent"); type(/Reason for this change/, "Why");
  await act(async () => { fireEvent.click(screen.getByText("Save")); });
  await pick(OTHER);
  await answer();
  expect(screen.getByText(`${VIDEO}: The subject changed; reload it.`)).toBeTruthy();
  expect(screen.queryByText(/Review the latest subject/)).toBeNull();
  expect((screen.getByText("Save") as HTMLButtonElement).disabled).toBe(false);
});

test("text typed during a save stays under a clear that is ticked and unticked", () => {
  const sent = { ...draftFrom(subject), description: "X", note: "N", reason: "Why" };
  const saved: Subject = { ...subject, revision: 4, note: "N", description: { ...subject.description!, human: "X" } };
  const next = draftAfterSave(sent, { ...sent, description: "X and more", note: "N and more", clearDescription: true, clearNote: true }, saved);
  expect(next).toMatchObject({ description: "X and more", note: "N and more", clearDescription: true, clearNote: true });
});

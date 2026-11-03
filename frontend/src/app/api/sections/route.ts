import { NextRequest, NextResponse } from 'next/server';

// Proxy for the Section Viewer panel. Every action goes to OUR backend:
//
// - Reads can't use the browser-side Supabase anon key: RLS blocks it on
//   section_states (an anon SELECT returns 0 rows), which is why the panel showed
//   "Failed to load content" for sections that did have content.
// - This file used to save edits to the original template's own server
//   (DENTAPP_API_URL, defaulting to gsd.keypersonofinfluence.com), sending users'
//   section text — ages, weights, injuries — to a third party. Never route user
//   data anywhere but the FitnessBuddy backend.

const AGENT_ID = 'fitness_buddy';

const getBackendApiUrl = () => {
  const isLocal = process.env.NEXT_PUBLIC_API_ENV === 'local';
  return (
    process.env.NEXT_PUBLIC_API_URL ||
    (isLocal
      ? process.env.VALUE_CANVAS_API_URL_LOCAL
      : process.env.VALUE_CANVAS_API_URL_PRODUCTION)
  );
};

const backendHeaders = (): Record<string, string> => ({
  'Content-Type': 'application/json',
  ...(process.env.VALUE_CANVAS_API_TOKEN && {
    Authorization: `Bearer ${process.env.VALUE_CANVAS_API_TOKEN}`,
  }),
});

const fail = (message: string, status: number) =>
  NextResponse.json({ success: false, message }, { status });

// Calls the backend and returns its JSON, or a NextResponse describing the failure.
async function callBackend(
  path: string,
  init: RequestInit
): Promise<{ ok: true; data: any } | { ok: false; response: NextResponse }> {
  const apiUrl = getBackendApiUrl();
  if (!apiUrl) {
    return { ok: false, response: fail('Backend API URL not configured', 500) };
  }
  const response = await fetch(`${apiUrl}${path}`, {
    ...init,
    headers: backendHeaders(),
    cache: 'no-store',
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = typeof data?.detail === 'string' ? data.detail : `Backend returned ${response.status}`;
    return { ok: false, response: fail(detail, response.status >= 500 ? 502 : response.status) };
  }
  return { ok: true, data };
}

export async function POST(req: NextRequest) {
  try {
    const { action, userId, sectionId, threadId, content, refinementPrompt } = await req.json();

    const finalUserId = Number(userId);
    if (!Number.isInteger(finalUserId) || finalUserId <= 0) {
      return fail('Invalid userId', 400);
    }
    // Every section belongs to a conversation; without a thread there is nothing to read.
    if (!threadId) {
      return NextResponse.json({ success: true, data: action === 'get-all-sections' ? { sections: [] } : null });
    }

    const qs = `user_id=${finalUserId}&thread_id=${encodeURIComponent(threadId)}`;
    const section = sectionId ? encodeURIComponent(String(sectionId)) : '';

    switch (action) {
      case 'get-all-sections': {
        const r = await callBackend(`/sections/${AGENT_ID}?${qs}`, { method: 'GET' });
        if (!r.ok) return r.response;
        return NextResponse.json({ success: true, data: { sections: r.data.sections ?? [] } });
      }

      case 'get-section-content': {
        if (!section) return fail('sectionId is required', 400);
        const r = await callBackend(`/sections/${AGENT_ID}/${section}?${qs}`, { method: 'GET' });
        if (!r.ok) return r.response;
        const s = r.data.section;
        return NextResponse.json({
          success: true,
          data: s
            ? {
                content: { text: s.text },
                is_completed: !!s.is_completed,
                current_version: 1,
                created_at: s.updated_at,
                updated_at: s.updated_at,
              }
            : null,
        });
      }

      case 'refine-section': {
        if (!section || !refinementPrompt) return fail('sectionId and refinementPrompt are required', 400);
        const r = await callBackend(`/sections/${AGENT_ID}/${section}/refine`, {
          method: 'POST',
          body: JSON.stringify({
            user_id: finalUserId,
            thread_id: threadId,
            refinement_prompt: refinementPrompt,
          }),
        });
        if (!r.ok) return r.response;
        return NextResponse.json({ success: true, data: r.data });
      }

      case 'update-section-content': {
        if (!section || typeof content !== 'string' || !content.trim()) {
          return fail('sectionId and non-empty content are required', 400);
        }
        // One call does it all: the backend writes the Supabase row AND the
        // conversation's checkpointed state, which is what the plan is built from.
        const r = await callBackend(`/sections/${AGENT_ID}/${section}`, {
          method: 'PUT',
          body: JSON.stringify({ user_id: finalUserId, thread_id: threadId, text: content }),
        });
        if (!r.ok) return r.response;
        return NextResponse.json({ success: true, data: r.data });
      }

      default:
        return fail(`Unknown action: ${action}`, 400);
    }
  } catch (error) {
    return fail(error instanceof Error ? error.message : 'Unknown error', 500);
  }
}

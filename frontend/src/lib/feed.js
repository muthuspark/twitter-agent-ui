import { ownerFetch, renewOwnerSession } from "./ownerSession";
import { buildTweetActionPayload } from "./social";

export function isEnglishFeedPost(tweet) {
  const isEnglish = (language) => typeof language === "string" && language.trim().toLowerCase() === "en";
  return isEnglish(tweet?.lang) && (!tweet.quotedTweet?.text || isEnglish(tweet.quotedTweet.lang));
}

export async function submitFeedAction(tweet, action, request = ownerFetch, renewSession = renewOwnerSession) {
  if (!tweet?.id || !["like", "bookmark"].includes(action)) throw new Error("Choose a valid post action.");
  const options = {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(buildTweetActionPayload(tweet, action)),
  };
  let response = await request("/api/growth/approve", options);
  if (response.status === 403 && request !== ownerFetch) {
    await renewSession();
    response = await request("/api/growth/approve", options);
    if (response.status === 403) globalThis.dispatchEvent?.(new CustomEvent("owner-session-expired", { detail: { message: "The local app session expired. Sign in again." } }));
  }
  const body = await response.json().catch(() => ({}));
  if (!response.ok || body.ok !== true || body.record?.result?.ok === false) {
    throw new Error(body.detail || `Unable to ${action} this post. Please try again.`);
  }
  return body;
}

export function mergeFeedPage(existing, page, requestedCursor, visitedCursors = new Set()) {
  const tweets = [...existing];
  const ids = new Set(existing.map((tweet) => String(tweet.id)));
  for (const tweet of page.tweets ?? []) {
    if (!tweet?.id || ids.has(String(tweet.id))) continue;
    ids.add(String(tweet.id));
    tweets.push(tweet);
  }
  const nextCursor = page.next_cursor || null;
  const hasMore = Boolean(page.has_more && nextCursor && nextCursor !== requestedCursor && !visitedCursors.has(nextCursor));
  return { tweets, added: tweets.length - existing.length, nextCursor: hasMore ? nextCursor : null, hasMore };
}

export function safeMediaUrl(url) {
  try {
    const parsed = new URL(url);
    return parsed.protocol === "https:" ? parsed.href : "";
  } catch {
    return "";
  }
}

export function mediaAltText(media, index = 0) {
  for (const value of [media?.altText, media?.alt_text, media?.ext_alt_text, media?.description]) {
    if (typeof value === "string" && value.trim()) return value.trim();
  }
  return `Image ${index + 1}. No description provided.`;
}

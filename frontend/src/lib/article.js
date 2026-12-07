import MarkdownIt from "markdown-it";
import { ownerFetch } from "./ownerSession";

const markdown = new MarkdownIt({ html: false, linkify: false, typographer: false });
const defaultValidate = markdown.validateLink.bind(markdown);
markdown.validateLink = value => {
  if (!defaultValidate(value)) return false;
  try {
    const url = new URL(value, "https://x.com");
    return ["https:", "http:", "mailto:"].includes(url.protocol) && !url.username && !url.password;
  } catch { return false; }
};

markdown.renderer.rules.link_open = (tokens, index, options, env, renderer) => {
  const pageOrigin = globalThis.location?.origin || "https://x.com";
  tokens[index].attrSet(
    "href",
    new URL(tokens[index].attrGet("href"), env.linkBase || env.articleSourceUrl || pageOrigin).href,
  );
  tokens[index].attrSet("target", "_blank");
  tokens[index].attrSet("rel", "noopener noreferrer");
  return renderer.renderToken(tokens, index, options);
};
const defaultImage = markdown.renderer.rules.image;
markdown.renderer.rules.image = (tokens, index, options, env, renderer) => {
  const token = tokens[index];
  try {
    const pageOrigin = globalThis.location?.origin || "https://x.com";
    let url = new URL(token.attrGet("src"), env.articleSourceUrl || pageOrigin);
    const sameOriginImageProxy = url.origin === pageOrigin && url.pathname === "/api/articles/image";
    if (!sameOriginImageProxy && ["http:", "https:"].includes(url.protocol)) {
      const proxy = new URL("/api/articles/image", pageOrigin);
      proxy.searchParams.set("url", url.href);
      url = proxy;
    }
    const resolvedProxy = url.origin === pageOrigin && url.pathname === "/api/articles/image";
    if (url.protocol !== "https:" && !resolvedProxy) return markdown.utils.escapeHtml(token.content);
      token.attrSet("data-article-src", url.href);
    token.attrSet("src", "data:image/gif;base64,R0lGODlhAQABAAD/ACwAAAAAAQABAAACADs=");
  } catch { return markdown.utils.escapeHtml(token.content); }
  token.attrSet("referrerpolicy", "same-origin");
  return defaultImage(tokens, index, options, env, renderer);
};

function articleLinkBase(sourceUrl, fallback) {
  try {
    const parsed = new URL(sourceUrl);
    if (["x.com", "twitter.com", "mobile.twitter.com"].includes(parsed.hostname.toLowerCase())) return "https://x.com/";
  } catch { /* Use the page origin when no article source is available. */ }
  return sourceUrl || fallback;
}

export function renderArticleMarkdown(text, articleSourceUrl = "") {
  // Raw HTML is disabled. Never render untrusted article HTML directly.
  const tokens = markdown.parse(String(text || ""), {});
  const levels = tokens.filter(token => token.type === "heading_open").map(token => Number(token.tag.slice(1)));
  const shift = levels.length ? 2 - levels.reduce((smallest, level) => Math.min(smallest, level), 6) : 0;
  for (const token of tokens) {
    if (token.type === "heading_open" || token.type === "heading_close") token.tag = `h${Math.min(Number(token.tag.slice(1)) + shift, 6)}`;
  }
  return markdown.renderer.render(tokens, markdown.options, { articleSourceUrl, linkBase: articleLinkBase(articleSourceUrl, "https://x.com") });
}

export function articleDate(value) {
  if (!value) return "";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "" : new Intl.DateTimeFormat("en", { year: "numeric", month: "long", day: "numeric" }).format(date);
}

const ARTICLE_IMAGE_CONCURRENCY = 4;
let activeArticleImageLoads = 0;
let activeScreenImageLoads = 0;
const articleImageQueue = [];
const articleLoadControllers = new WeakMap();
const articleLoadPromises = new WeakMap();

function scheduleArticleImage(task, signal, priority = false) {
  return new Promise((resolve) => {
    const item = { task, resolve, signal, priority };
    if (signal?.aborted) return resolve(false);
    item.abortHandler = () => {
      const index = articleImageQueue.indexOf(item);
      if (index >= 0) articleImageQueue.splice(index, 1);
      resolve(false);
    };
    signal?.addEventListener("abort", item.abortHandler, { once: true });
    articleImageQueue.push(item);
    drainArticleImageQueue();
  });
}

function drainArticleImageQueue() {
  while (activeArticleImageLoads < ARTICLE_IMAGE_CONCURRENCY && articleImageQueue.length) {
    const priorityIndex = articleImageQueue.findIndex(item => item.priority);
    if (priorityIndex < 0 && activeScreenImageLoads >= 3) return;
    const item = articleImageQueue.splice(priorityIndex < 0 ? 0 : priorityIndex, 1)[0];
    if (item.signal?.aborted) { item.resolve(false); continue; }
    activeArticleImageLoads += 1;
    if (!item.priority) activeScreenImageLoads += 1;
    Promise.resolve().then(item.task).then(item.resolve, () => item.resolve(false)).finally(() => {
      item.signal?.removeEventListener("abort", item.abortHandler);
      activeArticleImageLoads -= 1;
      if (!item.priority) activeScreenImageLoads -= 1;
      drainArticleImageQueue();
    });
  }
}

async function fetchArticleImage(image, signal) {
  const source = image.dataset.articleSrc;
  if (!source) return false;
  for (let attempt = 0; attempt < 4; attempt += 1) {
    try {
      const response = await ownerFetch(source, { signal: AbortSignal.any([signal, AbortSignal.timeout(25_000)]) });
      if (response.status === 503 && attempt < 3) {
        await new Promise(resolve => setTimeout(resolve, 250 * (2 ** attempt)));
        continue;
      }
      if (!response.ok) return false;
      const blob = await response.blob();
      if (signal.aborted) return false;
      const blobUrl = URL.createObjectURL(blob);
      const probe = new Image();
      probe.src = blobUrl;
      try {
        await probe.decode();
        const loaded = probe.naturalWidth > 0 && !signal.aborted;
        if (loaded) {
          image.dataset.articleBlobUrl = blobUrl;
          image.dataset.articleLoaded = "true";
          image.src = blobUrl;
        }
        else URL.revokeObjectURL(blobUrl);
        return loaded;
      } catch {
        URL.revokeObjectURL(blobUrl);
        return false;
      }
    } catch {
      if (signal.aborted) return false;
      if (attempt >= 3) return false;
      await new Promise(resolve => setTimeout(resolve, 250 * (2 ** attempt)));
    }
  }
  return false;
}

export async function loadArticleImages(root, options = {}) {
  if (!options.signal && articleLoadPromises.has(root)) return articleLoadPromises.get(root);
  const controller = options.controller || new AbortController();
  const signal = options.signal || controller.signal;
  if (root && !options.signal) articleLoadControllers.set(root, controller);
  const images = Array.from(root?.querySelectorAll('img[data-article-src]:not([data-article-loaded="true"]):not([data-article-load-failed="true"])') || []);
  const promise = Promise.all(images.map(async image => ({ image, loaded: await scheduleArticleImage(() => fetchArticleImage(image, signal), signal, options.priority === true) })));
  if (!options.signal && root) {
    articleLoadPromises.set(root, promise);
    promise.finally(() => { if (articleLoadPromises.get(root) === promise) articleLoadPromises.delete(root); });
  }
  return promise;
}

function articleImageReady(image) {
  return image.dataset?.articleSrc
    ? image.dataset.articleLoaded === "true" && image.complete && image.naturalWidth > 0
    : image.complete && image.naturalWidth > 0;
}

export function disposeArticleImageUrls(root) {
  articleLoadControllers.get(root)?.abort?.();
  articleLoadControllers.delete(root);
  articleLoadPromises.delete(root);
  for (const image of root?.querySelectorAll("img[data-article-blob-url]") || []) {
    if (image.dataset.articleShared !== "true") URL.revokeObjectURL(image.dataset.articleBlobUrl);
    delete image.dataset.articleBlobUrl;
    delete image.dataset.articleShared;
  }
}

export async function waitForArticleImages(root, timeoutMs = 30000) {
  const images = Array.from(root?.querySelectorAll("img") || []);
  const controller = new AbortController();
  const ordinary = images.filter(image => !image.complete).map(image => new Promise(resolve => {
    let timer;
    const finish = () => {
      clearTimeout(timer);
      image.removeEventListener("load", finish);
      image.removeEventListener("error", finish);
      controller.signal.removeEventListener("abort", finish);
      resolve();
    };
    image.addEventListener("load", finish, { once: true });
    image.addEventListener("error", finish, { once: true });
    controller.signal.addEventListener("abort", finish, { once: true });
    timer = setTimeout(finish, timeoutMs);
  }));
  const pending = Promise.all([loadArticleImages(root, { controller, priority: true }), ...ordinary]);
  let timer;
  const timedOut = await Promise.race([pending.then(() => false), new Promise(resolve => { timer = setTimeout(() => resolve(true), timeoutMs); })]);
  clearTimeout(timer);
  if (timedOut) controller.abort();
  return images.filter(image => !articleImageReady(image) || (image.complete && image.naturalWidth <= 0)).length;
}

export function replaceFailedArticleImages(root) {
  const images = Array.from(root?.querySelectorAll("img") || []);
  let replaced = 0;
  for (const image of images) {
    if (articleImageReady(image)) continue;
    const blobUrl = image.dataset.articleBlobUrl;
    if (blobUrl && image.dataset.articleShared !== "true") URL.revokeObjectURL(blobUrl);
    const alt = image.getAttribute("alt")?.trim();
    if (alt) {
      const replacement = document.createElement("span");
      replacement.className = "article-image-alt";
      replacement.textContent = alt;
      image.replaceWith(replacement);
    } else {
      image.remove();
    }
    replaced += 1;
  }
  return replaced;
}

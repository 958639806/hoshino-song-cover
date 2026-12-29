import { lstat, readFile } from "node:fs/promises";
import { dirname, isAbsolute, join } from "node:path";
import { fileURLToPath } from "node:url";
import { homedir } from "node:os";
import { hasUnreadableVoiceAfter, newerQqCoverInputs, readQqCoverGroupContext, readQqCoverMergedLeadIn,
  readQqCoverUtterance } from "./qq-completion.js";

function voiceMention(text) {
  const clean = stripAddressee(text.normalize("NFKC")).replace(/《[^》\n]*》|“[^”\n]*”|「[^」\n]*」|"[^"\n]*"/gu," ").replace(/[^\S\n]+/gu," ");
  if (/(?:别用|不用|不要用|不想用|没说用|他说|她说|先别|或者|不是用|例如|比如)/u.test(clean)) return;
  // A beneficiary can occur on either side of 用. Keep both the descriptor
  // and the following request outside the label, including across a comma.
  const before = /(?:^|[,。!?\n])\s*(?:请你?|麻烦你?|我想|能不能|可以|能否|先)?\s*(?:帮我|替我|给我|为我)?\s*(?:使)?用\s*([\p{L}\p{N}_.·()\- ]{1,56}?)\s*(?:的?\s*(?:声音|音色|声线))?\s*,?\s*(?:请你?|麻烦你?)?\s*(?:来)?(?:帮我|替我|给我|为我)?\s*(?:来)?(?:普通版?)?翻唱/gu;
  const after = /(?:^|[,。!?\n])\s*(?:音色|声线|演唱音色)\s*(?:选用|用|选|是|:)\s*([\p{L}\p{N}_.·()\- ]{1,56}?)\s*(?=$|[,。!?\n])/gu;
  const tail = /(?:^|[,。!?\n])\s*(?:改)?用\s*([\p{L}\p{N}_.·()\- ]{1,56}?)\s*的?(?:声音|音色|声线)\s*(?=$|[,。!?\n])/gu;
  const changed=/(?:^|[,。!?\n])\s*(?:声音|演唱音色|音色|声线)\s*(?:换成|改为|改成)\s*([\p{L}\p{N}_.·()\- ]{1,56}?)\s*(?=$|[,。!?\n])/gu;
  const trailing=/(?:^|[,。!?\n])\s*(?:改)?用\s*([\p{L}\p{N}_.·()\- ]{1,56}?)吧\s*(?=$|[,。!?\n])/gu;
  // A comma can make the same span match both the prefix and suffix forms.
  const slots = new Map();
  for (const pattern of [before,after,tail,changed,trailing]) {
    for (const m of clean.matchAll(pattern)) if (!slots.has(m.index)) slots.set(m.index,m[1].trim());
  }
  const labels = [...new Set(slots.values())];
  if (labels.length > 1) {
    const correction = [...clean.matchAll(changed)].at(-1);
    return correction && correction.index===Math.max(...slots.keys()) ? correction[1].trim() : null;
  }
  const [name] = labels;
  if (name && !/^(?:这首歌?|这个|那个|那首歌?|它|这个链接|这个音源|原调|原曲|默认(?:音色)?|普通版?|你(?:自己)?(?:的声音|的音色)?|默认声音)$/u.test(name)) return name;
}

const voiceKey = s => typeof s === "string" ? s.normalize("NFKC").trim().toLowerCase().replace(/\s+/gu," ") : "";

// This is a read-only veto, never a substitute for the worker's authoritative
// voice resolution. Keep catalog contents private.
async function voiceCatalogRows(file, workspace, signal) {
  try {
    const info = await lstat(file);
    if (!info.isFile() || info.size > 1024*1024) return [];
    const doc = JSON.parse(await readFile(file,{encoding:"utf8",signal}));
    const rows = workspace ? doc?.voices : doc;
    if (Array.isArray(rows)) return rows;
  } catch {
    // Missing or unreadable catalogs are not proof of a specific voice.
  }
  return [];
}

async function explicitVoiceMismatch(api, label, supplied, signal, onlyCatalogNames=false) {
  if (!label || voiceKey(label) === voiceKey(supplied)) return false;
  const root = api.rootDir && isAbsolute(api.rootDir) ? api.rootDir :
    api.source && isAbsolute(api.source) ? dirname(api.source) : dirname(fileURLToPath(import.meta.url));
  const local = process.env.HOSHINO_VOICE_CATALOG || join(homedir(),".openclaw","workspace","voices","voices.json");
  const [builtins, saved] = await Promise.all([
    voiceCatalogRows(join(root,"scripts","voices.json"),false,signal),
    voiceCatalogRows(local,true,signal)
  ]);
  const wanted = new Set(), proposed = new Set();
  function compare(row, names) {
    if (typeof row?.id !== "string" || !/^[a-f0-9]{32}$/iu.test(row.id)) return;
    const id = row.id.toLowerCase();
    const labels = names.map(voiceKey).filter(Boolean);
    if (labels.includes(voiceKey(label))) wanted.add(id);
    if (supplied && (labels.includes(voiceKey(supplied)) || id===voiceKey(supplied))) proposed.add(id);
  }
  for (const row of builtins) compare(row, [row?.name, ...(Array.isArray(row?.aliases)?row.aliases:[])]);
  for (const row of saved) {
    const short = typeof row?.title === "string" ? row.title.replace(/[（(][^()（）]*[）)]/gu,"").trim() : "";
    compare(row, [row?.title,short,row?.alias,...(Array.isArray(row?.nicknames)?row.nicknames:[])]);
  }
  if (onlyCatalogNames && wanted.size===0) return false;
  return wanted.size !== 1 || proposed.size !== 1 || !proposed.has(wanted.values().next().value);
}

async function lookupRecording(reference, signal) {
  const requestSignal = AbortSignal.any([signal, AbortSignal.timeout(5_000)]);
  let {id, url} = reference;
  for (let redirects = 0; !id && url && redirects < 4; redirects++) {
    const short = new URL(url);
    if (short.hostname !== "163cn.tv") return;
    short.protocol = "https:";
    const response = await fetch(short, {redirect:"manual", signal:requestSignal});
    await response.body?.cancel();
    const location = response.headers.get("location");
    if (![301, 302, 303, 307, 308].includes(response.status) || !location) return;
    ({id, url} = songReference(new URL(location, short).href) ?? {});
  }
  if (!id) return;
  const endpoint = new URL("https://music.163.com/api/song/detail/");
  endpoint.searchParams.set("ids", JSON.stringify([Number(id)]));
  const response = await fetch(endpoint, {headers:{Referer:"https://music.163.com/"},
    redirect:"error", signal:requestSignal});
  if (!response.ok) {
    await response.body?.cancel();
    return;
  }
  const catalog = await response.json();
  const recording = Array.isArray(catalog?.songs) && catalog.songs.find(row => String(row?.id) === id);
  const title = catalogLabel(recording?.name);
  if (!title) return;
  const album = catalogLabel(recording.album?.name);
  return {
    id,
    title,
    aliases: [recording.alias, recording.transNames, recording.transName].flat()
      .map(catalogLabel).filter(Boolean).slice(0, 12),
    artists: Array.isArray(recording.artists) ? recording.artists.slice(0, 8)
      .flatMap(artist => [artist?.name, ...(Array.isArray(artist?.alias) ? artist.alias.slice(0, 3) : [])])
      .map(catalogLabel).filter(Boolean) : [],
    ...(album ? {album} : {}),
  };
}

function catalogLabel(value) {
  return typeof value === "string" ? value.replace(/\p{C}/gu, "").trim().slice(0, 160) : "";
}

const songIdPattern = /^[1-9][0-9]{0,14}$/u;
const decimalSong = /^\p{Nd}+$/u;
export const songSourceSchema = {
  type: "string", enum: ["title", "id"],
  description: "仅在 song 全是数字时填写。数字是歌名（如《1989》）用 title，明确用网易云歌曲 ID 时用 id。"
};

export function isDecimalSong(song) {
  return typeof song === "string" && decimalSong.test(song.trim());
}

export function numericSongId(song) {
  if (!isDecimalSong(song)) return undefined;
  const id = decimalDigits(song.trim());
  return songIdPattern.test(id) ? id : undefined;
}

const neteaseHosts = new Set(["music.163.com", "y.music.163.com", "163cn.tv"]);
// Preserve surrounding punctuation; a wide question mark starts a query only when a key follows.
const urlPattern = /[hｈ][tｔ][tｔ][pｐ][sｓ]?[:：][/／][/／](?:[^\s<>"'`。，、！：；？¿¡،؛؟…\p{Ps}\p{Pe}\p{Pi}\p{Pf}\p{Extended_Pictographic}\p{Cf}]|？(?=[a-zａ-ｚ][a-z0-9_ａ-ｚ０-９＿]*[=＝]))+/giu;
const appSharePrefix = /^分享[^\r\n]{1,100}的单曲\s*《[^\r\n]{1,160}》\s*[:：]/u;
const appShareAttribution = /[（(]\s*(?:来自\s*[@＠]?|[@＠])\s*网易云音乐\s*[）)]/u;
const appShareInstructions = /复制这段文字打开网易云音乐[，,]\s*立即收听/u;
const trailingLinkPunctuation = /^[\s，,。.!！?？;；]*$/u;
const neteaseLinkBeforeHan = /^https?:\/\/(?:163cn\.tv\/[a-z0-9_-]+|(?:y\.)?music\.163\.com\/(?:#\/)?(?:m\/)?song\/?\?id=[1-9][0-9]{0,14})(?=\p{Script=Han})/iu;
const plainHanComment = /^\p{Script=Han}[\p{Script=Han}\p{Script=Latin}\p{M}\p{Nd}~.,!?;]*$/u;

function looksLikeNeteaseShare(value) {
  return appSharePrefix.test(value) || appShareAttribution.test(value) || appShareInstructions.test(value);
}

function asciiWidth(text) {
  return text.replace(/[\uff01-\uff5e]/gu, character => String.fromCharCode(character.charCodeAt(0) - 0xfee0));
}

function songLinkTokenEnd(token) {
  // Split chat text only after the app's short slug or plain numeric song URL.
  // Leave encoded paths, extra query fields, and other URLs uninterpreted.
  const ascii = asciiWidth(token);
  const link = neteaseLinkBeforeHan.exec(ascii)?.[0];
  return link && plainHanComment.test(ascii.slice(link.length)) ? link.length : token.length;
}

function normalizeSongLinkToken(token) {
  return asciiWidth(token.slice(0, songLinkTokenEnd(token))).replace(/[.,!?;]+$/u, "");
}

function songReference(value) {
  if (typeof value !== "string") return undefined;
  const text = asciiWidth(value.trim());
  const numericId = numericSongId(text);
  if (numericId) return { id: numericId };
  const joinedLink = neteaseLinkBeforeHan.exec(text)?.[0];
  if (joinedLink && /https?:\/\//iu.test(text.slice(joinedLink.length))) return undefined;
  const hostname = /^https?:\/\/([a-z0-9.]+)(?::[0-9]+)?(?=[/?#]|$)/iu.exec(text)?.[1];
  if (!neteaseHosts.has(hostname?.toLowerCase())) return undefined;
  let url;
  try { url = new URL(text); } catch { return undefined; }
  if (!neteaseHosts.has(url.hostname) || url.username || url.password || url.port) return undefined;
  const route = (url.hash ? url.hash.slice(1) : url.pathname + url.search).replace(/^\/+/u, "");
  const question = route.indexOf("?");
  const path = question < 0 ? route : route.slice(0, question);
  const ids = question < 0 ? [] : new URLSearchParams(route.slice(question + 1)).getAll("id");
  const id = url.hostname !== "163cn.tv" && /^(?:m\/)?song\/?$/u.test(path) &&
    ids.length === 1 && songIdPattern.test(ids[0]) ? ids[0] : undefined;
  if (id || url.hostname === "163cn.tv") return { id, url: url.href };
}

export function normalizeNeteaseSongReference(value) {
  if (typeof value !== "string") return value;
  const [link, other] = value.matchAll(urlPattern);
  if (!link || other) return value;
  const prefix = value.slice(0, link.index).trim();
  const suffix = value.slice(link.index + link[0].length)
    .replace(appShareAttribution, "").replace(appShareInstructions, "");
  if ((prefix && appSharePrefix.exec(prefix)?.[0] !== prefix) || !trailingLinkPunctuation.test(suffix)) return value;
  const url = normalizeSongLinkToken(link[0]);
  return songReference(url)?.url ? url : value;
}

export function containsCoverUrl(text) {
  return !text.matchAll(urlPattern).next().done;
}

export function singleNeteaseSongLink(text, proposedTitle) {
  if (proposedTitle != null) {
    const copiedTitle = /分享[^\r\n]{1,100}?的单曲\s*《([^》\r\n]{1,160})》\s*[:：]/u.exec(text)?.[1];
    if (!copiedTitle || foldedLabel(copiedTitle) !== foldedLabel(proposedTitle)) return undefined;
  }
  const [link, other] = text.matchAll(urlPattern);
  if (!link || other) return undefined;
  const value = normalizeSongLinkToken(link[0]);
  if (songReference(value)?.url) return value;
}

function decimalDigits(text) {
  // Unicode decimal digits use groups of ten, including contiguous style variants.
  return text.normalize("NFKC").replace(/\p{Decimal_Number}/gu, digit => {
    const code = digit.codePointAt(0);
    let zero = code;
    while (/\p{Decimal_Number}/u.test(String.fromCodePoint(zero - 1))) --zero;
    return String((code - zero) % 10);
  });
}

function containsSongReference(utterance, reference, linkOnly = false) {
  let matchingLink = false;
  const plain = utterance.replace(urlPattern, token => {
    const found = songReference(normalizeSongLinkToken(token));
    if (found && (reference.url === found.url || (reference.id && reference.id === found.id))) {
      matchingLink = true;
    }
    return " ";
  });
  if (matchingLink || !reference.id || linkOnly) return matchingLink;
  // Compare whole number tokens, excluding fragments of decimals or other IDs.
  return (decimalDigits(plain).match(/[0-9]+(?:[.,][0-9]+)*/gu) ?? []).includes(reference.id);
}

function coverRequestOutsideShare(text) {
  const [link, other] = text.matchAll(urlPattern);
  if (!link || other) return undefined;
  const beforeLink = text.slice(0, link.index);
  const afterLink = text.slice(link.index + songLinkTokenEnd(link[0]));
  const heading = /分享[^\r\n]{1,100}?的单曲\s*《[^》\r\n]{1,160}》\s*[:：]\s*$/u.exec(beforeLink);
  const attribution = appShareAttribution.exec(afterLink.trimStart());
  if (!heading || attribution?.index !== 0) return undefined;
  let rest = afterLink.trimStart().slice(attribution[0].length).trimStart();
  const instructions = appShareInstructions.exec(rest);
  if (instructions?.index === 0) rest = rest.slice(instructions[0].length);
  return (beforeLink.slice(0, heading.index) + "\n" + rest).trim();
}

function transcriptsOf({text, alternateText}) {
  return alternateText && alternateText.trim() !== text.trim() ? [text, alternateText] : [text];
}

function hasSongReference(reference, data, utterance, approvedDraftUtterances) {
  if (!reference || transcriptsOf(utterance).every(text => containsSongReference(text, reference))) return true;
  if (data.proposal.action !== "order" || data.proposal.song !== data.draft?.song ||
      data.draft.songIds || data.draft.songSource === "title") return false;
  // A previously reviewed draft can retain the ID of a selected NetEase result.
  if (data.proposal.choice === undefined && reference.id &&
      data.resolvedRecording?.id === reference.id && approvedDraftUtterances.length) return true;
  return approvedDraftUtterances.some(prior => transcriptsOf(prior).every(text => containsSongReference(text, reference)));
}

function foldedLabel(value) {
  return typeof value === "string" ? value.normalize("NFKC").toLocaleLowerCase()
    .replace(/[\p{P}\p{Z}\p{C}]/gu, "") : "";
}

function hasLabel(foldedUtterance, labels) {
  return labels.some(label => {
    const folded = foldedLabel(label);
    return folded.length >= 2 && foldedUtterance.includes(folded);
  });
}

function hasSpokenTitle(text, song) {
  const title = foldedLabel(song);
  if ([...title].length === 1) {
    return text.normalize("NFKC").toLocaleLowerCase().split(/[\p{P}\p{Z}\p{C}]+/u).includes(title);
  }
  return Boolean(title && foldedLabel(text).includes(title));
}

const titleQuotes = ["「」", "『』", "《》", "〈〉", "【】", "«»", "‹›", "“”", "‘’", "„“", '""', "''"];
const catalogLabelDelimiters = [...titleQuotes, "()", "[]"];

function quotesDecimalTitle(text, song) {
  const number = song.normalize("NFKC").trim();
  const normalized = text.normalize("NFKC");
  return titleQuotes.some(([open, close]) => {
    const fragments = normalized.split(open.normalize("NFKC")).slice(1);
    return fragments.some(fragment => {
      const end = fragment.indexOf(close.normalize("NFKC"));
      return end > 0 && fragment.slice(0, end).trim() === number;
    });
  });
}

function spokenCatalogChoice(text, candidates, requireTitle) {
  const folded = foldedLabel(text);
  const literal = text.normalize("NFKC").toLocaleLowerCase().replace(/\s/gu, "");
  function namesCandidate(labels) {
    return labels.some(label => {
      const name = foldedLabel(label);
      if (!name) return false;
      if ([...name].length > 1) return folded.includes(name);
      // One character is evidence only as a complete reply or a delimited name.
      return folded === name || catalogLabelDelimiters.some(([open, close]) => literal.includes(open + name + close));
    });
  }
  const titles = new Set(candidates.flatMap(candidate => [candidate.title, ...candidate.aliases]).map(foldedLabel));
  const artists = new Set(candidates.flatMap(candidate => candidate.artists).map(foldedLabel));
  const titleMatches = candidates.filter(candidate => namesCandidate([candidate.title, ...candidate.aliases]));
  if (requireTitle && !titleMatches.length) return;
  // Repeating a shared title is not evidence for the one album or performer
  // that also happens to use that name.
  const filters = [
    candidates.filter(candidate => !titles.has(foldedLabel(candidate.album)) &&
      !artists.has(foldedLabel(candidate.album)) && namesCandidate([candidate.album])),
    candidates.filter(candidate => namesCandidate(candidate.artists.filter(artist => !titles.has(foldedLabel(artist))))),
    titleMatches,
  ].filter(matches => matches.length);
  if (!filters.length) return;
  const matched = candidates.filter(candidate => filters.every(matches => matches.includes(candidate)));
  return matched.length === 1 ? matched[0] : undefined;
}

// Attachment authorization is enforced by the host, never by a path in conversation text.
export function boundCoverOptions({ lyrics, ...options }) {
  return { ...options, ...(lyrics ? { lyrics: true } : {}) };
}

// The current QQ model is the only semantic decision maker. These checks
// can reject an existing proposal, never synthesize one from chat text.
const quotedSongs = text => [...text.matchAll(/《([^》\r\n]{1,160})》/gu)].map(m => m[1].trim());
const sourceLabel = value => typeof value === "string" ?
  value.normalize("NFKC").toLowerCase().replace(/\s+/gu,"") : "";
function hasSourceLabel(text, value) {
  const key = sourceLabel(value);
  return Boolean(key && sourceLabel(text).includes(key));
}

function withoutLinksOrTitles(text) {
  return text.replace(urlPattern, token=>" "+token.slice(songLinkTokenEnd(token))).normalize("NFKC").replace(/《[^》\n]*》/gu, " ").trim();
}

function stripAddressee(text) {
  // Compare display names literally. A mention on its own never orders a cover.
  const custom = process.env.HOSHINO_QQ_BOT_NAME?.trim();
  const names = custom ? [custom, "星野"] : ["星野"];
  let rest = text.trim();
  for (;;) {
    const tagged = /^@[^\s,，。!?！？:：]{1,64}(?=[,，。!?！？:：\s]|$)/u.exec(rest)?.[0];
    const prefix = tagged || names.find(name => rest.startsWith(name) &&
      /^(?:[,，。!?！？:：\s]|$)/u.test(rest.slice(name.length)));
    if (!prefix) return rest;
    rest = rest.slice(prefix.length).replace(/^[,，。!?！？:：\s]+/u, "");
  }
}

function isStandaloneShare(text) {
  const untagged = stripAddressee(text);
  const urls = [...untagged.matchAll(urlPattern)];
  if (!urls.some(m=>songReference(normalizeSongLinkToken(m[0])))) return false;
  const only = singleNeteaseSongLink(untagged);
  if (only && normalizeNeteaseSongReference(untagged) === only &&
      !urls.some(m=>songLinkTokenEnd(m[0]) < m[0].length)) return true;
  // A repeated link, a salutation, or an emoji adds no instruction.
  const outside = coverRequestOutsideShare(untagged) ?? withoutLinksOrTitles(untagged);
  return !/[\p{L}\p{N}]/u.test(outside) ||
    /^(?:分享(?:给你|歌曲|音乐|单曲)?|分享一下|分享这首歌?|这首歌?|推荐|转发|引用原消息|引用|(?:有人|他|她|好友)发(?:来|了))[：:、“”"'。.!…\s]*$/u.test(outside);
}

// These checks can only veto or constrain the current chat model's proposal.
// Ignore song titles and URLs when looking for instructions or questions.
function aboutCovers(body) {
  const words = stripAddressee(body).replace(/\s+/gu,"");
  if (/(?:朋友|同学|群友|他|她|别人|有人|我同事)(?:说|问|写道|发来)(?:过|了)?[:“「"]|(?:举例|示例|打个比方|举个例子).{0,18}(?:翻唱|唱歌|下单)/u.test(words)) return true;
  if (/(?:有没有|有没|有过|有人|是否有|哪里有|哪儿有|听过|听没听过|听说过|知道|搜搜|搜一下|找找|找一下|推荐)(?:(?![,。;!?](?:请你?|麻烦你?|帮我|给我|替我|为我)).){0,28}翻唱(?:过|版本|版|的版本|的歌|作品|吗|么|嘛|没|[?。]|$)|有(?:什么|哪些|别的|其他|好听的|不同的)?翻唱(?:过|版|的版本|作品|吗|么|嘛|没)|(?:谁|哪位|哪些人).{0,14}翻唱过|翻唱(?:版本|版).{0,18}(?:有吗|有没有|在哪|好听吗|听过|谁唱|叫什么|哪[个里]|推荐|怎么样)/u.test(words)) return true;
  if (/(?:翻唱(?:这首歌?|一首歌)?[,。]?你(?:会|能|可以|行)吗|(?:谁|哪位)的翻唱(?:版)?好听|有没有人翻唱过)/u.test(words)) return true;
  if (/(?:有哪些|都有什么|有几种|查看|列出|能用哪些|支持哪些|能选哪些).{0,12}(?:音色|声线)|(?:音色|声线).{0,8}(?:列表|有哪些|有几种|能用吗)/u.test(words)) return true;
  // A polite request with a beneficiary is different from an ability question.
  return /^(?:请问|问一[下句]|想问一下|我想知道)?(?:你们?|机器人)?(?:现在|到底|真的|还|是否)?(?:能否|会不会|可不可以|能不能|支持|会|能|可以)(?:用.{1,25}?)?(?:普通)?翻唱.{0,28}(?:[?]|[吗么嘛呢呀啊]$|[吗么嘛呢呀啊]。$)/u.test(words)
    && !/(?:帮我|替我|给我|请你|麻烦你)/u.test(words);
}

// Apply only to a proposed order or draft. This must never start a search,
// consume a choice or turn a bare share into an order. Work on the request
// outside titles and URLs, not on the text of the recording itself.
function notOrderingNow(text, pendingTitle) {
  const body = stripAddressee(withoutLinksOrTitles(text)).replace(/\s+/gu,"");
  if (!body) return false;

  // Quoted orders are examples, not requests. A quoted title after an
  // actual request is fine. Do not use a trailing quotation as a command.
  const quotation = /[“「『"]([^”」』"\n]*)[”」』"]/gu;
  const words = body.replace(quotation,"");
  if ([...body.matchAll(quotation)].some(m=>/翻唱|帮我唱|点歌|下单/u.test(m[1])) &&
      !/(?:翻唱|帮我唱|请你唱|按这句做)/u.test(words)) return true;
  const hypothetical = /(?:如果|假如|假设|假使|倘若|要是|万一|打个比方).{0,48}(?:翻唱|让你唱|请你唱|点歌|下单|帮我唱|做一首|做个试听)/u;
  const postponed = /(?:等(?:到|我|你|有|下|会|一|明|周|晚)|待会|稍后|回头|以后|之后|改天|有空|有机会|明天|后天|今晚|下周|周末|下次|过几天|晚点).{0,22}(?:再|才).{0,12}(?:翻唱|唱歌|帮我唱|点歌|提交|下单|做)/u;
  const scheduled = /(?:明天|后天|今晚|下周|周末|下次|改天)(?:可以|能不能|能否|能|请你?)?(?:帮我|替我|给我|再)?翻唱/u;
  const withdrawn = /(?:先缓一?缓|先不做|先别开始|不是要你唱|还没让你|只是讨论|我问的是|我只是想知道|(?:这单|这一单|这次|刚才那单|这首|订单)(?:先|就)?(?:撤回|作废|取消|别做)|(?:翻唱|下单)[,。]?(?:改天|以后|下次)再说)/u;
  if ([hypothetical,postponed,scheduled,withdrawn].some(re=>re.test(words))) return true;

  const reported = /(?:别人|朋友|同学|群友|有人|他|她|同事)(?:刚才|之前|曾经)?(?:说|提到|问|表示|想要|打算|要我|在).{0,28}(?:翻唱|点歌|唱一首)/u;
  const example = /(?:翻唱|点歌).{0,25}(?:是歌词|只是举例|只是示例|不是真的|不是点歌|翻译成|翻成.{1,6}[文语])|(?:复述|润色|翻译|改写|模拟|解释).{0,24}(?:翻唱|点歌)/u;
  const cost = /(?:多少(?:钱|积分|点数|额度|时间|分钟|秒钟|token|费用|次)|(?:需要|要|等|花)几(?:分钟|秒钟?|小时|个点)|贵不贵|收费吗|要钱吗|价格是|花了?多久|要等多久|扣费吗|花费多少|需要多久|要多久|怎么收费|什么价|用什么音色|是什么音色)/iu;
  if ([reported,example,cost].some(re=>re.test(words))) return true;
  if (isSafeInterruption(text)) return true;

  // Questions about a song, the service, or past performances can contain
  // a real catalog title. A substring hit cannot turn them into a request.
  const question = /[?]|(?:吗|嘛|么|呢)[。!]*$|(?:是不是|会不会|是什么|什么样|为什么|在哪里|在哪儿|怎么|如何|有什么|哪一[种版首]|有多少|多少|什么意[思义]|啥意思|谁[的唱]|是谁|讲什么|讲了什么|讲的什么|表达什么|有没有|有哪些|是哪个|适合翻唱)/u;
  const directed = /(?:帮我|替我|给我|为我|麻烦你|请你?|我要你|我想听你|让你)(?:用.{1,32}?)?(?:做个?|来个?|重新|再|现在|普通版?)?(?:翻唱|反唱|唱|重做)|(?:请|帮我|给我)把.{0,28}翻唱/u;
  const polite = /(?:^|[,。;!])(?:普通版?)?翻唱(?:一下|下|哈|吧|一首|一版)?[,。]?(?:好不好|好[嘛吗么]|可以吗|行不行|ok)[?。!]*$/iu;
  const completed = /唱(?:过|完|好了|了|的|完了)(?:吗|没|了没|了吗|没有|是|哪|什么|多久|[?。])|(?:之前|上次|昨天|刚才|刚刚|以前|那次).{0,18}翻唱.{0,14}(?:了吗|过吗|用的|用了|是谁|是什么|哪首|哪一版|什么时候|还在吗|了没)/u;
  if (completed.test(words) && question.test(words)) return true;
  // Only the exact requested title can be interrogative. Never exempt a
  // price inquiry, acknowledgement, withdrawal or status question above.
  if (pendingTitle && sourceLabel(text)===sourceLabel(pendingTitle)) return false;
  if (/\p{Script=Han}/u.test(words) && !/カバー|歌って|\b(?:cover|sing)\b/iu.test(words) &&
      !directed.test(words) && !polite.test(words) && question.test(words)) return true;
  const past = /(?:之前|上面|上次|刚才|昨天|刚刚|已经|原来|以前|那次).{0,16}翻唱(?:过|完|了|是|得)|翻唱(?:是不是|过了|过吗|过没|得怎么样)/u;
  const existing = /(?:喜欢|听过|听了|看到|听到|看过)(?:了|过)?(?:你|他|她)?的?翻唱(?:版|了|[。!?]|$)/u;
  if (!directed.test(words) && (past.test(words) || existing.test(words))) return true;
  return /^(?:我|他|她)(?:刚才|昨天|最近|很|好|正在|在|特别|最)?(?:喜欢|在听|听到|听了|听过|想听原唱|分享|推荐)(?:了|过)?(?:这首歌?|的歌|音乐|的原唱|的翻唱)?(?:叫做?|是)?[。!,?]*$/u.test(words);
}

// A mention, title or original artist is not an instruction to use a voice.
// Retain an independently supplied label even if it also names the song.
function voiceInRequest(text, voice, song, explicit) {
  let body = sourceLabel(stripAddressee(text.normalize("NFKC").replace(/《[^》\n]*》/gu," ")));
  const key = sourceLabel(voice);
  // In unmarked titles the model may have copied just part of a title
  // into voice. Remove that title once before checking other evidence.
  if (!explicit && song && !quotedSongs(text).length) body=body.replace(sourceLabel(song),"");
  if (!key || !body.includes(key)) return false;
  const at = body.indexOf(key);
  if (explicit || at!==body.lastIndexOf(key)) return true;
  const before = body.slice(0,at), after = body.slice(at+key.length);
  if (/(?:原唱|歌手|演唱者)(?:是|为|:)?$/u.test(before) || /^(?:演唱|唱|原唱)的/u.test(after) ||
      (/(?:唱|唱一下|歌手|唱一首)$/u.test(before) && after.startsWith("的"))) return false;
  return key!==sourceLabel(song) || quotedSongs(text).length>0;
}

// “翻唱《…》，用某人” may instead specify a source, arrangement or key.
// Only an actual catalog match should constrain an otherwise ambiguous tail.
function finalVoiceOption(text) {
  const body=withoutLinksOrTitles(text);
  if (!body.includes("翻唱")) return;
  return /[,。;!\n]\s*(?:请|改|就)?用\s*([\p{L}\p{N}_.·()\- ]{1,56}?)\s*[。!]?\s*$/u.exec(body)?.[1].trim();
}

function requestsDefaultVoice(text) {
  const body = withoutLinksOrTitles(text).replace(/\s+/gu,"");
  if (/(?:别|不要|不用|不想|不选|不使用|不是|取消|排除|并非|不要再).{0,8}默认|默认.{0,5}(?:不要|不用|不选|不行|还是|或者)/u.test(body)) return false;
  return /(?:默认(?:的)?(?:音色|声音|声线|嗓音)(?=(?:帮我|给我|请你|来)?(?:普通)?(?:翻)?唱|吧|[,.。!;]|$)|(?:用|选|改回|切回|切换到|换回|换成|改成|改为|声音|声线|音色[:用选]?)(?:系统)?默认(?:的)?(?=翻唱|来唱|普通翻唱|吧|[,.。!;]|$)|\bdefaultvoice\b)/iu.test(body)
    || /^(?:系统)?默认(?:吧)?[。!]?$/u.test(body);
}

function defaultVoiceLabel(value) {
  return typeof value === "string" && /^(?:(?:系统)?默认(?:的)?(?:声音|音色|声线|嗓音)?|default(?:voice)?)$/u.test(sourceLabel(value));
}

function vetoed(text, verifiedVoice) {
  const body = withoutLinksOrTitles(text);
  if (/(?:怎么|如何|支持|有.{0,6}功能|能不能教|教我|需要什么|怎么才能).{0,18}翻唱|(?:翻唱|唱).{0,16}(?:这个功能|功能吗|怎么用|怎么操作|是什么意思)|(?:还没|尚未|没)(?:想好|确定|决定|定下来|定|选好)|(?:不知道|没定|没选好).{0,14}(?:整首|试听|哪首)|(?:还在|先)(?:考虑|犹豫)|(?:不(?:是真|实际)|不要实际|别真的)(?:下单|操作|执行)/u.test(body)) return true;
  if (/(?:カバー|歌わ|歌って|送信|再送)(?:しないで|はしないで|しません|不要|ないで|ほしくない)|(?:やめて|撤回します|キャンセルします)|\b(?:no (?:hagas|cantes|env[ií]es)|no quiero|ne fais pas|ne chante pas|don.t actually submit)\b/iu.test(body)) return true;
  if (/(?:时长|起点|范围|选段|试听|整首).{0,15}(?:不确定|未定|没定|待定|还没选|没决定|看情况|再决定)|(?:秒|分钟|整首|整曲|试听).{0,6}(?:还是|或(?:者)?).{0,14}(?:秒|分钟|整首|整曲|试听)(?![^\n。]{0,10}(?:改为|决定用|确定要|最后选))/u.test(body)) return true;
  if (/(?:请问|怎么|如何).{0,20}(?:翻唱|カバー)(?:这个|这首|一首歌|吗)?\s*[?？]|(?:この|その|この曲の)?.{0,12}(?:版|バージョン)(?:は何(?:秒|分)|はいくら)?(?:ですか|でしょうか)|(?:能|可以|会)翻唱(?:这个|吗|么)?\s*[?？]|(?:怎么|如何)翻唱(?:这个|一首歌)?(?:[?？\s]|$)/u.test(body)) return true;
  const unsettled = /(?:拿不定主意|还没(?:有)?(?:选好|选定|定好|决定)|尚未选定|没作决定|先问(?:问)?我|等我(?:确认|决定|选择|选好|选定)|让我(?:再)?选一下|还在(?:犹豫|纠结)|选不出来|不知道选哪个|not (?:yet )?decided|haven.t decided|undecided|ask me (?:first|which)|まだ決めていない|迷ってい)/iu;
  if (unsettled.test(body)) return true;
  const negative = /(?:不需要|无需|不用|不要|不必|不准|禁止|先不|没让|没叫|没要|不想|别|別)\s*(?:再|让你|给我|帮我|替我|现在|真的|实际|做|开始|用.{1,16}?)?(?:翻唱|唱|下单|提交|做|制作|重发|发给|发送|发到|领取|换歌)/u;
  const withdrawn = /(?:^|[,。;!?\s])(?:算了|等一下|先等[等下]|先别(?:做|发|唱)|先暂停|先不要|放弃翻唱|取消(?:这首|翻唱|订单|点歌|吧)?|撤回(?:请求|这首)?|都取消|不唱了|不用下单)(?:$|[,。;!?\s])/u;
  const quoted = /(?:举例|示例|转述|复述|引用|转发|模板).{0,20}(?:翻唱|重发|领取)|(?:他说|她说|别人说|有人说|他问|她问|转发的消息)\s*[:「“"]|[「“"].{0,65}(?:翻唱|重发|领取).{0,65}[」”"].{0,28}(?:什么意思|怎么|模板|例子|示例|指令)/u;
  const conditional = /(?:如果|假如|假设|要是).{0,50}(?:就|再|才)(?:帮我|给我)?(?:翻唱|唱|制作|提交)/u;
  const negatedEnglish = /\b(?:do not|don't|never|stop|cancel|hold off|not asking (?:you )?to)\s+(?:a |the |my |this )?(?:cover|sing|make|send|resend|order|submit)\b/iu;
  // A catalog name can contain a word such as "example". Ignore only
  // its exact, host-confirmed occurrence for the quotation check. Keep
  // negations, conditions and any separate quote markers in the message.
  const spoken = verifiedVoice && voiceMention(text);
  const quoteText = spoken && voiceKey(spoken) === voiceKey(verifiedVoice) ?
    body.replace("用" + spoken, "用…") : body;
  // Discard only the interjection inside an explicit *range* correction.
  // A withdrawal on its own or a later cancellation still vetoes the order.
  const corrected = body.replace(/((?:\d|半|[一二两三四五六七八九十])\s*(?:秒钟?|分钟)|整首|整曲|全曲|完整版)(\s*[,。;!]\s*)算了\s*[,。;!]?\s*(?=(?:改成|改为|换成|最后选|最终改为)\s*(?:整首|整曲|全曲|完整版|试听|前[\d半]))/gu,"$1$2");
  return aboutCovers(quoteText) || quoted.test(quoteText) || withdrawn.test(corrected) ||
    [negative, conditional, negatedEnglish].some(rule=>rule.test(body)) ||
    /(?:纯分享|只(?:是)?分享|仅分享|只点评|不要分析|只想问|引用一下|引用原消息)/u.test(body);
}

function competingSource(text) {
  const refs = [...text.matchAll(urlPattern)].map(([token]) => songReference(normalizeSongLinkToken(token)))
    .filter(Boolean).map(ref => ref.id || ref.url);
  return new Set(refs).size > 1;
}

function commentaryOnly(text) {
  const body = withoutLinksOrTitles(text);
  return /点评|评价|分析|听起来|好听|觉得怎么样|听听看|推荐给你|是什么歌|歌词是什么|音乐理解|rate this|review this/iu.test(body) &&
    !/(?:帮我|请你?|给我|我要|想要|再来|再给我|然后|顺便|同时|改成|用.{1,36})(?:做|制作|来)?(?:一首|一下|普通)?翻唱|(?:帮我|请|给我)唱|^翻唱(?:$|\s)/u.test(body);
}

function hasExternalSource(text) {
  return [...text.matchAll(urlPattern)].some(([token]) => {
    const value = normalizeSongLinkToken(token);
    return !songReference(value) && !/^https:\/\/(?:www\.)?fish\.audio\/(?:m\/|model\/)?[a-f0-9]{32}(?:[/?#]|$)/iu.test(value);
  });
}

function choiceMatches(text, choice) {
  const raw = withoutLinksOrTitles(text).normalize("NFKC").trim();
  const token = /(?:^|选(?:择)?|要|第|就|用|[,，:。、 ]|#)(?:第\s*)?([1-4一二三四])(?=\s*(?:个|号|首|项|版|种|条|吧|就|番|つ目|$|[,。!?\s]))/gu;
  const nums = [...raw.matchAll(token)].map(m => Number(m[1]) || "〇一二三四".indexOf(m[1]));
  const ordinal = /\b(primera?|primero|segund[oa]|tercer[ao]?|cuart[oa])\b/iu.exec(raw);
  if (ordinal) nums.push(["pri","seg","ter","cua"].indexOf(ordinal[1].slice(0,3).toLowerCase()) + 1);
  const word = /\b(first|second|third|fourth)\b/iu.exec(raw);
  if (word) nums.push(["first","second","third","fourth"].indexOf(word[1].toLowerCase()) + 1);
  return nums.length > 0 && nums.every(n => n === choice);
}

function durationNumber(value) {
  if (/^\d+(?:\.\d+)?$/u.test(value)) return Number(value);
  const digit = ch => "零一二三四五六七八九".indexOf(ch === "两" ? "二" : ch);
  if (/^零[一二两三四五六七八九]$/u.test(value)) return digit(value[1]);
  if (/^[一二两三四五六七八九]?十[一二两三四五六七八九]?$/u.test(value)) {
    const [tens, units] = value.split("十");
    return (tens ? digit(tens) : 1) * 10 + (units ? digit(units) : 0);
  }
  return value.length===1 ? digit(value) : NaN;
}

// Parse only timing that can be checked against an already proposed order.
// Endpoints are absolute times; the worker takes a start plus a duration.
const timeToken = /(?<![\d.])(?:(\d{1,3}):(\d{2})(?![\d:])|半\s*分钟|(\d{1,5}(?:\.\d{1,3})?|[零一二两三四五六七八九十]{1,3})\s*(分钟|分[钟鐘]?(?!贝|貝)|秒(?:钟)?|seconds?\b|secs?\b|s\b|minutes?\b|mins?\b))/giu;
function timePoints(body) {
  const tokens = [...body.matchAll(timeToken)];
  const points = [];
  for (let i=0; i<tokens.length; i++) {
    const m=tokens[i], next=tokens[i+1];
    let end=m.index+m[0].length;
    const minutes=/^(?:分|min)/iu.test(m[4] ?? "");
    let value;
    if (m[1]!=null) value=Number(m[2])<60 ? Number(m[1])*60+Number(m[2]) : NaN;
    else if (!m[3]) value=30;
    else {
      value=durationNumber(m[3])*(minutes ? 60 : 1);
      if (minutes && next && /^(?:秒|s)/iu.test(next[4] ?? "") && /^\s*$/u.test(body.slice(end,next.index))) {
        const sec=durationNumber(next[3]);
        value=sec<60 ? value+sec : NaN;
        end=next.index+next[0].length;
        i++;
      } else if (minutes && body[end]==="半") {
        end++;
        value+=30;
      }
    }
    points.push({index:m.index,end,value});
  }
  return points;
}

function suppliedRange(text) {
  const raw = withoutLinksOrTitles(text);
  const changes = /(?:改为|改成|换成|现在要|现在只要|决定用|最终选|最后选|最后改成|最终改为)\s*(?:唱|做|翻唱|选)?\s*(?:整首|整曲|全曲|完整版|整歌|全首|只?试听|前?(?:\d{1,4}(?:\.\d+)?|[一二两三四五六七八九十]{1,3}|半)\s*(?:秒|分钟)|前半)/gu;
  const tail = [...raw.matchAll(changes)].at(-1);
  const body = (tail ? raw.slice(tail.index) : raw)
    .replace(/(?:不用|不要|不需要|不选|别)\s*(?:试听|唱)?\s*(?:\d+|[一二三四五六七八九十两]+)\s*(?:秒|分钟)/gu," ")
    .replace(/(?:不用|不要|不必|无需|不是|别|不需要|不想要)\s*(?:做|唱|翻唱|做成)?\s*(?:整首|整曲|全曲|完整版|整歌|全首)/gu," ")
    .replace(/\bnot (?:the )?(?:full|entire|whole)(?: song| track)?\b/giu," ")
    // A shared seconds unit, e.g. “15 到 60 秒”. Do not take digits out of a track ID.
    .replace(/(?<![\d.:])(\d{1,4}(?:\.\d+)?)\s*((?:到|至|[-~～—–])\s*第?\s*\d{1,4}(?:\.\d+)?\s*秒)/gu,"$1秒$2");
  const full = /(?:整首|整曲|整歌|全首|全曲|整段歌曲|完整版|整一首|翻唱完整|唱完(?:整首)?|\b(?:full|entire|whole)\s*(?:track|song|cover)?\b|フル(?:で|バージョン|サイズ)|まるごと|丸ごと|曲全体|全部歌)/iu.test(body);
  const out = full ? {full:true} : {};
  const points=timePoints(body);
  const assign=(k,n)=>{
    if (out[k]!=null && out[k]!==n) out.conflict=true;
    out[k]=n;
  };
  for (let i=0;i<points.length;i++) {
    const p=points[i], next=points[i+1];
    if (!Number.isFinite(p.value) || p.value<0) return {conflict:true};
    if (next && /^\s*(?:起|开始)?\s*(?:唱|播|截取)?\s*(?:到|至|[-~～—–]|to|through)\s*第?\s*$/iu.test(body.slice(p.end,next.index))) {
      if (!(next.value>p.value) || points.length!==2 || full) return {conflict:true};
      return {start:p.value,seconds:Math.round((next.value-p.value)*1000)/1000};
    }
    const left=body.slice(0,p.index).trimEnd();
    const right=body.slice(p.end).trimStart();
    const offset = /(?:从|起点|开始于|跳过|自|第|starting at|from|start at)\s*[:=]?\s*$/iu.test(left) ||
      /^(?:处|附近)?(?:开始|起唱|起播|起试听|起试唱|起[,。 ]|起$|から)/u.test(right);
    if (offset) assign("start",p.value);
    else {
      assign("seconds",p.value);
      if (/(?:开头|前|最初(?:の)?|\bfirst)\s*$/iu.test(left)) assign("start",0);
    }
  }
  return out;
}

// Validate the requested gain locally. A digit in a song ID, an offset,
// or a request to change vocal loudness cannot prove a backing change.
function matchesBacking(text, proposal, draft) {
  const body=withoutLinksOrTitles(text).replace(/[−﹣]/gu,"-").replace(/[^\S\n]+/gu,"");
  const active = proposal.backingTrimDb != null ? "backingTrimDb" :
    proposal.backingDb != null ? "backingDb" : undefined;
  const cue=/(?:伴奏|背景音乐|背景音|配乐|BGM|backing(?:track)?)(?:的)?(?:声音|响度|音量|增益)?/iu;
  const number=/(?<![\d.])(?:([+\-正负加减])?(\d{1,3}(?:\.\d+)?|[零一二两三四五六七八九十]{1,3}))(?:dB|分贝|分貝)/giu;
  const gains=[];
  for (const clause of body.split(/[,;。!?\n]/u)) {
    if (!cue.test(clause)) continue;
    for (const m of clause.matchAll(number)) {
      const before=clause.slice(0,m.index);
      const source=cue.exec(before);
      if (!source) continue;
      const left=before.slice(source.index);
      if (/(?:人声|主唱|歌声|嗓音|vocal)/iu.test(left)) continue;
      if (/(?:别|无需|不要|不想|不用|不许|并非|不是|取消)/u.test(before.slice(Math.max(0,source.index-4)))) return false;
      const down=/(?:调低|调小|减小|降低|下调|下压|压低|减弱|削减|减去|降|压小|小一点|小点|小|decrease|reduce|lower)/iu.test(left);
      const up=/(?:调高|调大|提高|上调|增大|加大|加强|增益增加|增加|升高|升|大一点|大点|大|increase|raise|boost)/iu.test(left);
      const fixed=/(?:固定|设为|设成|设置为|设到|调到|调为|改为|改成|控制在|保持在|降到|升到|[调节低高]至)/u.test(left);
      const minus=/[-负减]/u.test(m[1] ?? "");
      const plus=/[+正加]/u.test(m[1] ?? "");
      if ((down && up) || (!fixed && (down && plus || up && minus))) return false;
      const magnitude=durationNumber(m[2]);
      if (!Number.isFinite(magnitude) || magnitude<0 || magnitude>24) return false;
      const relative=down || up || minus || plus;
      gains.push({value:minus || (down && !fixed) ? -magnitude : magnitude,
        key:fixed ? "backingDb" : relative ? "backingTrimDb" : undefined});
    }
  }
  if (!gains.length) return !active || draft?.[active]===proposal[active];
  return Boolean(active) && gains.every(({value,key})=>
    (!key || key===active) && value===proposal[active]);
}

function matchesRange(text, proposal, draft) {
  const range = suppliedRange(text);
  if (range.conflict) return false;
  const body=withoutLinksOrTitles(text).replace(/分[贝貝]|调整/gu,"");
  if (proposal.full && !range.full) {
    // An isolated offset is not permission to render the remaining track.
    if (/(?:不(?:用|要|必|需要|是|想要)|无需|别)\s*(?:做|唱|翻唱|做成)?\s*(?:整首|整曲|全曲|完整版|整歌|全首)|\bnot (?:the )?(?:full|entire|whole)\b/iu.test(body)) return false;
    if (!draft?.full && !/(?:唱|做|直)?到(?:底|最后|结束|结尾)|最後まで|to the end/iu.test(body) &&
        (range.start!=null || /(?:试听|试唱|片段|选段|前奏|副歌|主歌|一小段|一部分|半首)/u.test(body))) return false;
  }
  if (proposal.start === 0 && draft?.start !== 0 && range.seconds != null && range.start == null && !/(?:开头|起始|从头|最初|开始|first|beginning|from the start)/iu.test(text)) return false;
  for (const [key,value] of Object.entries(range)) {
    if (proposal[key] !== value) return false;
  }
  for (const key of ["start","seconds","full"]) {
    if (proposal[key] == null || proposal[key] === false || proposal[key] === draft?.[key]) continue;
    if (range[key] != null) continue;
    // Local checks must not reinterpret unfamiliar languages. A fabricated
    // change in a plain Chinese message with no range evidence is never OK.
    if (key==="full" && /到(?:底|最后|结束|结尾)|最後まで|to the end/iu.test(body)) continue;
    if (/[\p{Script=Han}]/u.test(text) && !/(?:秒|分|整|全|唱完|开头|起点|前奏|副歌|\d:\d|[0-9]\s*s\b)/iu.test(body)) return false;
  }
  return true;
}

function canCollect(text, jobId, group) {
  const body=text.normalize("NFKC").toLowerCase();
  const jobs=body.match(/(?<![a-z0-9_])[a-f0-9]{24}(?![a-z0-9_])/gu) ?? [];
  if (/[«“「『][^»”」』]*[»”」』].*(?:cito|模板|引用|转发|示例)|(?:me dijeron|solo lo cito|ne .{0,12}renvoi.{0,8}pas|no (?:lo )?reenv[ií]es|don.t (?:send|resend)|(?:もし|仮に).{0,24}(?:なら|場合))/iu.test(body)) return false;
  if (!jobs.length || jobs.some(id => id !== jobId) || vetoed(body)) return false;
  const words=body.replaceAll(jobId," ").replace(/\s+/gu,"");
  // The background worker always delivers both media parts to the origin.
  const partial=/(?:只|仅)(?:要|发|给|需要|发送|重发|补发)?(?:一[条个份段])?(?:文件|语音|mp3)|(?:不|别)(?:要|发|传|给|用)(?:发)?(?:文件|语音|mp3)/u;
  const targeted=/(?:其他群|别的群|另一个群|另一个会话|转发给|私发给|发给(?!我|本人)|(?:发|转|送)(?:到|去|至)(?!本群|群里|群聊里|本私聊|本会话|这里|这儿|当前|这个群|原群|此群).{0,32}(?:群|\d{5,}))/u;
  const report=/(?:能否|如何|怎么)(?:领取|重发)|(?:重发|领取|补发).{0,10}(?:成功|失败|问题|错误|了吗|没有)|(?:他|她|别人)(?:让|叫|请)我|[?？]|(?:不要|不用|先别|不必|不需要).{0,30}(?:重发|领取|补发|发送)|\b(?:only|another chat|instead|elsewhere)\b/iu;
  if (partial.test(words)||targeted.test(words)||report.test(body) ||
      /(?:再送|送信|送[っら]).{0,8}(?:ないで|しない|やめて|不要)|(?:受け取|送信).{0,8}(?:できない|失敗)/u.test(body)) return false;
  if (group ? /发.{0,3}私聊|私发|私信/u.test(words) : /发.{0,4}群/u.test(words)) return false;
  return /领取|重发|重新(?:发|投递)|补发|再发|发给我|取回|拿回|(?:发|送).{0,4}成品|\b(?:resend|re-?deliver|collect|send (?:it|me|the (?:finished|completed) cover))\b|再送|もう一度送って/iu.test(body);
}

export function validateCollectionSource(api, snapshot, jobId, mode, signal) {
  signal?.throwIfAborted();
  const input = readQqCoverUtterance(snapshot);
  if (!input || mode !== "ordinary" || readQqCoverMergedLeadIn(snapshot) === null) {
    return {kind:"unverified_intent",text:"无法确认这条消息的来源，本次没有重新投递。"};
  }
  if (!transcriptsOf(input).every(t => t.toLowerCase().includes(jobId))) {
    return {kind:"missing",text:"领取或重发时，请在同一条消息中带上完整任务号。"};
  }
  if (!transcriptsOf(input).every(t => canCollect(t,jobId,snapshot.sessionKey.includes(":group:")))) {
    return {kind:"unconfirmed_intent",text:"本次没有重新投递。查进度只传任务号，重发时请明确要求在当前会话领取完整成品。"};
  }
  if (hasUnreadableVoiceAfter(snapshot) || newerQqCoverInputs(snapshot).length) {
    return {kind:"collection_cancelled",text:"领取请求后又收到了消息，这次没有重新投递。"};
  }
}

// Displayed options are scoped to this specific authenticated requester and
// previous question. A new message is never a pre-authorized future command.
function isSafeInterruption(text) {
  const msg=withoutLinksOrTitles(text);
  // A price question can also contain a cancellation or a changed scope.
  if (containsCoverUrl(text) || quotedSongs(text).length ||
      /(?:先别|别做|不要|先不|不做|暂停|撤回|取消|作废|算了|改成|改为|换成|换歌|选第|stop|cancel|wait|やめて|中止|キャンセル)/iu.test(msg)) return false;
  if (/^(?:prix (?:du|de)|how much|what(?:'s| is) the price|is this free|cu[aá]nto (?:cuesta|cuestan)|多少钱|おいくら|いくら)[^。!\n]{0,56}[?？]$/iu.test(msg)) return true;
  if (/(?:何秒|何分|いくら|価格|料金)(?:ですか|でしょうか)[?？]?$/u.test(msg)) return true;
  if (/^كم (?:سعر|ثمن).{0,55}؟$/u.test(msg) && !containsCoverUrl(text)) return true;
  if (!vetoed(msg) && /^(?:请问|这个|这次|翻唱|普通版|现在|那|要|大概|还|得|这首|需要)*(?:多少钱|要钱吗|收费吗|多久|还要等多久|排队吗|做完了吗|有进度吗)[?？。!！\s]*$/u.test(msg) &&
      !containsCoverUrl(text) && !quotedSongs(text).length) return true;
  return /^(?:好的?|收到|谢谢(?:你)?|嗯嗯?|辛苦了|知道了|thanks?|ok(?:ay)?|👍)[\s。.!！~]*$/iu.test(text.trim());
}

function isSimpleOpening(text) {
  return /^(?:(?:星野|请|帮我|给我|想听|我想|用|普通版?|麻烦你|你|一下|一首|来|做|先|[, \s])*)\/?翻唱(?:一下|一首(?:歌)?|吧)?(?:[, ]*\s*(?:试听|试唱)?\s*(?:开头|前)?\s*(?:\d+|[一二三四五六七八九十]+)\s*秒|[, ]*(?:整首|整曲))?[.!。！\s]*$/u.test(text.normalize("NFKC").trim());
}

// Ignore an explicitly withdrawn, different title only when another clause
// actually identifies the final requested title. Preserve the later qualifiers.
function requestedClause(text) {
  const pieces = text.split(/[,。;!?\n]/u);
  const titles = quotedSongs(text);
  if (titles.length<2) return text;
  for (let i=pieces.length-1;i>0;i--) {
    const part=pieces[i], before=pieces.slice(0,i).join(",");
    if (!quotedSongs(part).length || !quotedSongs(before).length) continue;
    if (!/(?:改口|说错了|改为|改成|换成|改唱|只(?:翻)?唱|换歌|改用|其实只要|还是请|实际上|actually\b|instead\b)/iu.test(part) &&
        !(/(?:别|不要|不用|不唱|取消|撤回|不是)/u.test(before) && /翻唱|唱的是|我要|我选|只做|请唱|换成/u.test(part))) continue;
    return pieces.slice(i).join(",");
  }
  return text;
}

function titleMatches(text, song) {
  if (!song) return true;
  const names = quotedSongs(text);
  return names.length ? names.some(s => sourceLabel(s) === sourceLabel(song)) : hasSourceLabel(text, song);
}

// A replacement resets which earlier title can prove a proposal. Edits to
// the singer, start, duration or gain can keep using the previous title.
function namesAnotherTrack(text) {
  if (quotedSongs(text).length) return true;
  const body=withoutLinksOrTitles(text).replace(/\s+/gu,"");
  return /(?:改(?:为|成)?(?:翻)?唱|(?:歌曲|歌名|曲目|曲名)(?:改|换)(?:成|为)|换歌(?:成|为)|换一首(?:叫|唱)?)(?!(?:整首|整曲|全曲|完整版|前奏|副歌|主歌|开头|试听|从第?|前?\d+\s*秒))[\p{L}\p{N}]/u.test(body);
}

// Recover the ordinary preview only for a fresh, explicit, single title
// request with no timing at all. A stray full:true is never consent to
// render the whole track. Do not change inherited, edited or spoken ranges.
function plainTitlePreview(text, song) {
  const titles = quotedSongs(text);
  if (titles.length!==1 || sourceLabel(titles[0])!==sourceLabel(song)) return false;
  const body=stripAddressee(text.normalize("NFKC")).replace(/\s+/gu,"");
  const [before,after]=body.split(/《[^》\n]*》/u);
  if (!/^(?:请你?|麻烦你?|我想请你)?(?:帮我|替我|给我|为我)?(?:普通版?)?翻唱(?:一下)?$/u.test(before)) return false;
  return after!==undefined && !/(?:试听|试唱|范围|开头|秒|分|整|全|段|唱到|副歌|唱完|部分|一半|全部|时间|长度|时长)/u.test(after) &&
    /^[,。!;]*(?:(?:只)?(?:请)?(?:使用|用|选)?默认(?:的)?(?:声音|音色|声线)?|(?:歌名|名字|曲名|标题)(?:就)?是[\p{Script=Han}0-9]{1,16})?[。!]*$/u.test(after);
}

function invalidFileReference(song) {
  return typeof song === "string" && (/^(?:[/\\]|[a-z]:[\\/]|[.~]{1,2}[\\/]|(?:file|data|blob|javascript):|[a-z][a-z0-9+.-]*:\/\/)/iu.test(song.trim()) ||
    /[\u0000-\u001f\u007f]/u.test(song));
}


function excludedReference(text) {
  return /(?:不是|不要|别用|不选|不要选|排除|忽略)(?:那(?:个|条|首))?(?:链接|链接里|这首|那个|这条链接)|(?:发错|贴错|弄错|粘错|传错|错发).{0,12}(?:链接|地址|单曲)|(?:链接|地址|歌曲链接).{0,15}(?:发错|贴错|弄错|粘错|传错|不要用|作废)|(?:wrong|ignore|disregard|not (?:this|that)) (?:the )?(?:link|url)/iu.test(withoutLinksOrTitles(text));
}

// During a catalog conversation the sender can ask a question or correct
// a rejected selection. That input cannot submit or replace anything.
// For a *later* message arriving before commit, use the stricter rule above.
function mayKeepPending(input, data) {
  const text = input.text.trim().normalize("NFKC");
  if (input.kind !== "text" || data.mergedHistoryVeto || !data.priorToCurrent) return false;
  const neutral = !/(?:暂停|算了|撤回|取消|中止|先别|改成|改为|等等|等一下|不要|先不|别做|作废|不做|不唱|错了|やめ|ないで|キャンセル|(?:pause|cancel|stop|withdraw|instead|hold on|wait)\b)/iu.test(text);
  if (!neutral) return false;
  if (data.groupReplyTarget || data.groupReplyUnresolved ||
      /^(?:他问|她问|有人问|有人说|转述|举例|引用).*(?:意思|转述|举例|示例|[?？])/u.test(text)) return true;
  if (!data.pendingSubmission?.songIds?.length) return false;
  if (/(?:秒|分钟|整首|整曲|改唱|换歌|翻唱|音色|声线|<|https?:\/\/)/iu.test(text)) return false;
  return (data.pendingSubmission.spokenCandidates && /^[\p{L}\p{N} .・·]{1,40}$/u.test(text)) ||
    text.length<=96 && /^(?:第?[1-4一二三四](?:个|首|项|号|番|つ目)?|就用.+|专辑.+|アルバム.+)[。!?.\s]*$/u.test(text) ||
    sourceLabel(text) === sourceLabel(data.pendingSubmission.song) || /^[\p{L}\p{N}]{1,4}$/u.test(text);
}
// Same-turn evidence comes exclusively from the authenticated QQ hook. A
// model can choose an action, never an identity, a route, or a past message.
export async function validateCoverSource(api, snapshot, data, signal, approvedDraftUtterances = []) {
  signal?.throwIfAborted();
  const {proposal, draft} = data;
  if (proposal.mode && proposal.mode !== "ordinary" || draft?.mode && draft.mode !== "ordinary") return "unsupported_version";
  const utterance = readQqCoverUtterance(snapshot);
  const leadIn = utterance && readQqCoverMergedLeadIn(snapshot);
  if (!utterance || !leadIn || !utterance.text?.trim()) return "source_unavailable";
  const {kind} = utterance;
  const transcripts = transcriptsOf(utterance);
  const sourceCurrent = () => readQqCoverUtterance(snapshot) === utterance &&
    leadIn.every(([input, original]) => readQqCoverUtterance(input) === original);
  const sameDraft = Boolean(draft && approvedDraftUtterances.length);
  const action = proposal.action;
  const {song} = proposal;
  if (action === "check_pending_submission") {
    // The newer message has not necessarily reached the main model yet.
    // A pause is reversible. Committing an obsolete edit is not.
    return transcripts.every(isSafeInterruption) || mayKeepPending(utterance,data) ? {utterance} : "reject";
  }
  if (action === "check_repeated_correction") {
    const prior = data.repeatedCorrection;
    return prior?.currentText && sourceLabel(prior.currentText) === sourceLabel(utterance.text) ? {utterance} : "reject";
  }
  if (action === "recover_link_opening") {
    return !data.groupReplyUnresolved && !data.groupReplyTarget && kind === "text" &&
      isSimpleOpening(utterance.text) && matchesRange(utterance.text,proposal) ? {utterance} : "reject";
  }
  if (action === "cancel") {
    if (transcripts.some(t => /(?:不要|别|不用|没有|不想)(?:再|帮我)?取消|如何取消|怎么取消|取消了吗|能取消吗|取消了没|取消流程|不取消|不要撤回|别撤回|不能取消|可以取消吗|[?？]/u.test(t))) return "reject";
    return {utterance};
  }
  if (!["new","replace","order"].includes(action)) return "reject";
  if (data.groupReplyUnresolved && draft) return "reject";
  const group = readQqCoverGroupContext(snapshot, snapshot.rawSourceId);
  const shortReply = sameDraft && !transcripts.every(t => /翻唱|换歌|改唱|\bcover\b|カバー/iu.test(t));
  if (shortReply && (data.groupReplyTarget || data.groupReplyContext?.some(t => /[?？]|哪(?:一|个|首)|选.{0,6}(?:吗|呢)/u.test(t)))) return "reject";
  if (data.needsExplicitContinuation && !transcripts.every(t => /继续|接着|还是翻唱|请翻唱|resume|proceed|continue|続け/iu.test(t))) return "needs_continuation";
  if (typeof song === "string" && (!song.trim() || looksLikeNeteaseShare(song))) return "unsupported_song_link";
  const inferDecimalTitle = !proposal.songSource && !draft?.songIds && !data.resolvedRecording &&
    proposal.choice === undefined && kind === "text" && isDecimalSong(song) &&
    transcripts.every(text => quotesDecimalTitle(text, song));
  if (inferDecimalTitle) proposal.songSource = "title";
  if (song && transcripts.some(t=>t.trim()==="/翻唱")) return "reject";
  const {songSource} = proposal;
  let reference = songSource === "title" ? undefined : songReference(song);
  if (!reference && invalidFileReference(song)) return "unsupported_song_link";
  if (reference && transcripts.some(excludedReference)) return "reject";
  if (transcripts.some(hasExternalSource)) return "unsupported_song_link";
  if (transcripts.some(competingSource)) return "multiple_songs";
  if (transcripts.some(commentaryOnly)) return "reject";
  const sameSong = action === "order" && sameDraft && song && song === draft.song;
  const originalShare = kind === "text" && reference?.url && !draft &&
    ["order","new"].includes(action) && typeof data.previousSongShare === "string" &&
    singleNeteaseSongLink(data.previousSongShare) === song;
  const approvedOpener = sameDraft && !draft.song && action === "order";
  const merged = leadIn.filter(([,u]) => !approvedDraftUtterances.includes(u)).map(([,u])=>u.text);
  // A fresh, complete request can supersede earlier choices in a single turn.
  // Never let an isolated title, link, or numbered reply open an order.
  const supplied = transcripts.map(t=>t.trim());
  if (!sameDraft && supplied.some(text => isStandaloneShare(text) ||
      (song && (foldedLabel(text) === foldedLabel(song) || foldedLabel(stripAddressee(text))===foldedLabel(song))))) return "reject";
  if (supplied.some(isStandaloneShare) && !approvedOpener && !draft?.songIds?.length) return "reject";
  if (originalShare && supplied.some(t=>vetoed(t) || /^(?:好|是|对|可以|没错|yes|ok)[.!。！ ]*$/iu.test(t))) return "reject";
  if (originalShare && (group.groupReplyTarget || group.groupReplyUnresolved)) return "reject";
  const current = supplied.map(t=>{
    const text=excludedReference(t) ? coverRequestOutsideShare(t) ?? t : t;
    return quotedSongs(text).length>1 ? requestedClause(text.replace(/[，！？；]/gu,c=>c.normalize("NFKC"))) : text;
  });
  if (current.some(t=>vetoed(t,data.verifiedVoice))) return "reject";
  if (current.some(t=>notOrderingNow(t,approvedOpener && !reference ? song : undefined))) return "reject";
  if (!draft && current.some(t=>/^(?:请问)?(?:支持|能不能|能|会|可以|能否).{0,15}(?:翻唱|唱).{0,25}(?:吗|么)[?？。 ]*$/u.test(withoutLinksOrTitles(t)) &&
      !/(?:请你|帮我|给我)/u.test(t))) return "reject";
  if (current.some(t=>/(?:付费(?:版|模式|服务)?(?:的)?(?:翻唱|来唱|唱|做)|(?:翻唱|唱).{0,24}(?:用|走|选|要)付费(?:版)?|\bpaid (?:cover|version)\b)/iu.test(
    withoutLinksOrTitles(t).replace(/(?:不用|不要|别用|不是|不选|不走)\s*付费(?:版)?(?:翻唱)?/gu, " ")))) return "unsupported_version";
  if (current.some(t=>new Set(quotedSongs(t).map(sourceLabel)).size > 1 &&
      /(?:和|还有|以及|跟|都|再唱|也要|两首|、|及|同时)/u.test(withoutLinksOrTitles(t)))) return "multiple_songs";
  if (!sameDraft && !song && current.some(t=>!excludedReference(t) && (singleNeteaseSongLink(t)||quotedSongs(t).length))) return "reject";
  if (merged.some(t=>vetoed(t) || notOrderingNow(t))) return "reject";
  if (proposal.choice !== undefined && (!sameDraft || draft.songIds?.[proposal.choice-1] !== song)) return "unproven_song_id";
  if (proposal.choice !== undefined && !current.every(t=>choiceMatches(t,proposal.choice))) return "reject";
  if (proposal.artist && proposal.artist !== draft?.artist && !current.every(t=>hasSourceLabel(t,proposal.artist))) return "reject";
  if (proposal.method === "freevc" && draft?.method !== "freevc" &&
      !current.every(t=>/free\s*vc/iu.test(t))) return "reject";
  if (!current.every(t=>matchesBacking(t,proposal,draft))) return "reject";
  let dropVoice = false;
  // Ignore only a known default that the model added on its own.
  // Other unmentioned names must still match the authenticated request.
  const defaultName = process.env.HOSHINO_DEFAULT_VOICE_NAME?.trim();
  // "Use the default" refers to the installation setting, not to a Fish
  // catalog entry. Reset a voice inherited from a pending choice as well.
  const useDefault=current.every(requestsDefaultVoice);
  if ((!proposal.voice || defaultVoiceLabel(proposal.voice) || proposal.voice===defaultName) &&
      current.some(t=>/(?:别|不要|不想|不用|不许|不选|排除)(?:再|使用|用|选)?(?:系统)?默认(?:的)?(?:音色|声音|声线|嗓音)/u.test(withoutLinksOrTitles(t)))) return "reject";
  if (current.some(requestsDefaultVoice) && !useDefault) return "transcript_disagreement";
  if (useDefault) {
    const inherited = proposal.voice === draft?.voice && !data.currentFields?.includes("voice");
    if (!inherited && proposal.voice && !defaultVoiceLabel(proposal.voice) && proposal.voice!==defaultName) return "reject";
    delete proposal.voice;
    dropVoice = true;
  } else if (defaultVoiceLabel(proposal.voice) && !data.verifiedVoice) {
    // An unrequested placeholder must not erase a previously chosen voice.
    if (draft?.voice || current.some(t=>hasSourceLabel(t,proposal.voice))) return "reject";
    delete proposal.voice;
    dropVoice = true;
  } else if (defaultName && proposal.voice === defaultName && draft?.voice !== proposal.voice &&
      supplied.every(t=>!foldedLabel(t).includes(foldedLabel(defaultName)))) {
    delete proposal.voice;
    dropVoice = true;
  }
  // "The first N seconds" and "N seconds from 0" denote the same range.
  // Only normalize the anchor when every source explicitly says so and the
  // main model picked the same duration. Never infer a song or a duration.
  const anchored = proposal.seconds != null && !proposal.full &&
    (proposal.start == null || (proposal.start===draft?.start && !data.currentFields?.includes("start"))) &&
    current.every(text=>{
      const range=suppliedRange(text);
      return range.start === 0 && range.seconds === proposal.seconds;
    });
  if (anchored) proposal.start = 0;
  const dropFull = kind==="text" && !draft && !merged.length && !reference && !originalShare &&
    proposal.full===true && proposal.start==null && proposal.seconds==null &&
    song && current.every(t=>plainTitlePreview(t,song));
  if (dropFull) delete proposal.full;
  const timeout = AbortSignal.timeout(12_000);
  const sourceSignal = signal ? AbortSignal.any([signal, timeout]) : timeout;
  for (const t of current) {
    const name = voiceMention(t);
    if (name===null) return "reject";
    const tail = !name && !useDefault && finalVoiceOption(t);
    if (tail && await explicitVoiceMismatch(api,tail,proposal.voice,sourceSignal,true)) return "reject";
    if (name && !proposal.voice && !(useDefault && defaultVoiceLabel(name))) return "reject";
    if (name && proposal.voice && sourceLabel(name)!==sourceLabel(proposal.voice) && await explicitVoiceMismatch(api, name, proposal.voice, sourceSignal)) return "reject";
    if (proposal.voice && proposal.voice!==draft?.voice &&
        !voiceInRequest(t,proposal.voice,song,name)) return "reject";
    if (!matchesRange(t,proposal,draft) && !(merged.length && matchesRange(merged.join(" ") + " " + t,proposal,draft))) {
      return kind==="voice" && transcripts.length>1 ? "transcript_disagreement" : "reject";
    }
  }
  signal?.throwIfAborted();
  if (!sourceCurrent()) return "source_unavailable";
  const canLookUpSpokenTitle = kind==="voice" && !reference && (!draft?.songIds?.length || action!=="order") &&
    typeof song==="string";
  const hasTitle = canLookUpSpokenTitle ? transcripts.map(text => hasSpokenTitle(text, song)) : [];
  const titleDisagreement = hasTitle.length === 2 && hasTitle[0] !== hasTitle[1];
  const unprovenSpokenTitle = hasTitle.length > 0 && !hasTitle.some(Boolean) && !sameSong;
  if (song && !reference && kind==="text" && !draft?.songIds?.length) {
    // Never rescue a superseded title from earlier parts of the same batch.
    if (current.some(t=>namesAnotherTrack(t) && !titleMatches(t,song))) return "reject";
    const lastTitle = merged.findLast(namesAnotherTrack);
    const previouslyNamed = lastTitle ? titleMatches(requestedClause(lastTitle.normalize("NFKC")),song) :
      merged.some(m=>titleMatches(m,song));
    if (!current.every(t=>titleMatches(t,song) || previouslyNamed || (sameSong && !lastTitle))) return "reject";
  }
  const fromDisplayedChoice = Number.isSafeInteger(proposal.choice) && draft?.songIds?.[proposal.choice-1] === song;
  const referencedPreviousShare = originalShare;

  let referenceProven = referencedPreviousShare || fromDisplayedChoice ||
    hasSongReference(reference, data, utterance, approvedDraftUtterances);
  let recording;
  let artistConflicts = false;
  let replacementSong = inferDecimalTitle ? {song, songSource} : undefined;
  if ((!reference || !referenceProven) && data.proposal.action === "order" && data.draft?.songIds?.length &&
      typeof data.proposal.song === "string") {
    if (reference && !data.draft.songIds.includes(reference.id)) return "unproven_song_id";
    // A partial response cannot establish that a title, artist or album identifies
    // only one of the songs shown to the user.
    const candidates = await Promise.all(data.draft.songIds.map(async id => {
      try {
        return await lookupRecording({id:String(id)}, sourceSignal);
      } catch {
        return undefined;
      }
    }));
    if (candidates.some(candidate => !candidate)) return "catalog_unavailable";
    const selections = transcripts.map(text => spokenCatalogChoice(text, candidates, data.draft.spokenCandidates));
    const selected = selections[0];
    if (!selections.every(candidate => candidate === selected)) return "transcript_disagreement";
    if (selected) {
      if (reference && reference.id !== selected.id) return "unproven_song_id";
      recording = selected;
      reference = {id:recording.id};
      referenceProven = true;
      replacementSong = {song:recording.id};
      data.proposal.song = recording.id;
      delete data.proposal.songSource;
    } else if (reference) {
      return "unproven_song_id";
    }
  }
  if (reference) {
    if (songSource === "id" && !referenceProven) return "unproven_song_id";
    try { recording ||= await lookupRecording(reference, sourceSignal); }
    catch { /* A missing catalog answer cannot establish recording identity. */ }
    if (!recording) return "catalog_unavailable";
    if (!referenceProven) {
      // Restore a title search even when this guessed ID matches the artist.
      // Multiple recordings can share the same title and artist.
      const labels = [recording.title, ...recording.aliases];
      if (!transcripts.every(text => hasLabel(foldedLabel(text), labels))) {
        return "unproven_song_id";
      }
      replacementSong = {song:recording.title, ...(isDecimalSong(recording.title) ? {songSource:"title"} : {})};
      Object.assign(data.proposal,replacementSong);
      reference = undefined;
      recording = undefined;
      referenceProven = true;
    } else {
      artistConflicts = Boolean(data.proposal.artist && !recording.artists.some(name =>
        foldedLabel(name) === foldedLabel(data.proposal.artist)));
    }
  }
  signal?.throwIfAborted();
  if (sourceSignal.aborted || !sourceCurrent()) return "source_unavailable";
  if (recording) {
    if (draft?.songIds?.length && action==="order" && !draft.songIds.includes(recording.id) && supplied.some(isStandaloneShare)) return "reject";
    const labels = [recording.title,...recording.aliases].map(foldedLabel).filter(Boolean);
    const conflicting = current.some(t=>{
      const names=quotedSongs(t);
      if (names.length !== 1 || labels.includes(foldedLabel(names[0]))) return false;
      // NetEase share cards may combine the original title with a translated
      // title. Require both halves in catalog metadata, including the suffix.
      const pair = /^(.+?)\s*\(([^()]+)\)\s*$/u.exec(names[0].normalize("NFKC"));
      return !pair || foldedLabel(pair[1]) !== foldedLabel(recording.title) ||
        !recording.aliases.some(name=>foldedLabel(name)===foldedLabel(pair[2]));
    });
    if (artistConflicts || conflicting) return {utterance,songConflict:recording,...(dropVoice ? {dropVoice} : {})};
  }
  const confirmedRangeFields = kind === "text" && draft?.pendingRange ?
    Object.keys(draft.pendingRange).filter(key => data.currentFields?.includes(key) &&
      proposal[key]!=null && current.every(t=>suppliedRange(t)[key]===proposal[key])) : [];
  return {utterance,
    ...(dropFull ? {dropFull:true} : {}),
    ...(anchored ? {fromBeginning:true} : {}),
    ...(titleDisagreement ? {lookupOnly:true} : {}),
    ...(unprovenSpokenTitle ? {unprovenSpokenTitle:true} : {}),
    ...(replacementSong ? {replacementSong} : {}), ...(dropVoice ? {dropVoice} : {}),
    ...(recording ? {recording} : {}),
    ...(confirmedRangeFields.length ? {confirmedRangeFields} : {})};
}

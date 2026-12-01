"""Makes every piece of text and every photo on a built page editable from the client dashboard,
and applies the client's edits to them.

Copy that lives in content/site.json is already marked by build_site.py (data-e and friends).
Everything else on the page (headings in the templates, buttons, menus, footer, hero photos...)
gets a key worked out from the template itself, and the client's changes are stored under that
key in site.json's "free" block:

  free.text[key]    new wording for an element's own text (child elements are left alone)
  free.img[key]     a different photo for an <img>, or null to remove it
  free.add[key]     photos the client added below a spot on the page (older edits; new ones are blocks)
  free.hide[key]    true: the element, or a whole section of the page, is removed
  free.href[key]    where a link or button goes instead
  free.blocks[key]  blocks (headings, text, photos, buttons...) the client added below a spot
  free.sections[id] a section the client added: {style, cols: [[block, ...], ...]}
  free.layout[page] the order of the page's sections, by section key or new section id

Removed things stay in the page with class x-gone (hidden by style.css), so they can be brought back.
The dashboard's frame.js draws blocks and sections exactly like render_block and render_section do.

A key comes from the element's tag and original text (or a photo's original file), so it stays
put when other parts of the page change. Header, footer and mobile-bar keys are shared by every
page; the rest belong to one page. Edits for keys that no longer exist are simply not shown.
"""
import hashlib, html, re
from html.parser import HTMLParser

VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'source', 'track', 'wbr'}
SKIP_TAGS = {'head', 'script', 'style', 'svg', 'noscript', 'textarea', 'select', 'option', 'template', 'title'}
SKIP_CLASSES = {'lightbox'}
SHARED_TAGS = {'header', 'footer'}
SHARED_CLASSES = {'actionbar'}
# Added photos go after the nearest of these around the spot the client picked (frame.js matches it).
BLOCK = {'p', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'ul', 'ol', 'figure', 'details', 'blockquote', 'div', 'section', 'dl', 'table', 'form'}
KEY = re.compile(r'^[kpes][0-9a-f]{10}(-\d{1,3})?$')
STYLES = ('light', 'tint', 'dark', 'brand', 'accent')
YOUTUBE = re.compile(r'(?:youtube\.com/(?:watch\?(?:[^#]*&)?v=|embed/|shorts/|live/)|youtu\.be/)([A-Za-z0-9_-]{11})')
VIMEO = re.compile(r'vimeo\.com/(?:video/)?(\d{6,12})')
# Section boundaries while reassembling a page. Client text is HTML-escaped, so it can't contain these.
MARK = re.compile(r'<!--x-sec:(\d+|end)-->')


class Node:
    __slots__ = ('tag', 'attrs', 'start', 'tag_end', 'end', 'parent', 'runs', 'skip', 'in_e', 'shared')

    def __init__(self, tag, attrs, start, tag_end, parent):
        self.tag, self.attrs, self.start, self.tag_end, self.parent = tag, dict(attrs), start, tag_end, parent
        self.end = tag_end
        self.runs = []  # [start, end] spans of the element's own text, in source order
        classes = set((self.attrs.get('class') or '').split())
        p = parent
        self.skip = tag in SKIP_TAGS or bool(classes & SKIP_CLASSES) or 'data-noedit' in self.attrs or bool(p and p.skip)
        self.in_e = bool(p and (p.in_e or 'data-e' in p.attrs))
        self.shared = tag in SHARED_TAGS or bool(classes & SHARED_CLASSES) or bool(p and p.shared)


class Scan(HTMLParser):
    def __init__(self, doc):
        super().__init__(convert_charrefs=False)
        self.doc = doc
        self.lines = [0]
        for m in re.finditer('\n', doc):
            self.lines.append(m.end())
        self.stack, self.nodes = [], []
        self.feed(doc)
        self.close()

    def pos(self):
        line, col = self.getpos()
        return self.lines[line - 1] + col

    def _open(self, tag, attrs, void):
        start = self.pos()
        n = Node(tag, attrs, start, start + len(self.get_starttag_text()), self.stack[-1] if self.stack else None)
        self.nodes.append(n)
        if not void:
            self.stack.append(n)

    def handle_starttag(self, tag, attrs):
        self._open(tag, attrs, tag in VOID)

    def handle_startendtag(self, tag, attrs):
        self._open(tag, attrs, True)

    def handle_endtag(self, tag):
        if not any(n.tag == tag for n in self.stack):
            return
        end = self.doc.index('>', self.pos()) + 1
        while self.stack:
            n = self.stack.pop()
            n.end = end
            if n.tag == tag:
                break

    def _text(self, raw):
        if not self.stack:
            return
        s = self.pos()
        runs = self.stack[-1].runs
        if runs and runs[-1][1] == s:
            runs[-1][1] = s + len(raw)
        else:
            runs.append([s, s + len(raw)])

    def handle_data(self, data):
        self._text(data)

    def handle_entityref(self, name):
        self._text(f'&{name};')

    def handle_charref(self, name):
        self._text(f'&#{name};')


def _hash(*parts):
    return hashlib.sha1('|'.join(parts).encode()).hexdigest()[:10]


def _norm(raw):
    return ' '.join(html.unescape(raw).split())


def _esc(s):
    return html.escape(s, quote=False)


def _attr(s):
    return html.escape(s).replace('&#x27;', "'")


def _set_attr(tag_text, name, value):
    """Sets (or with value None removes) an attribute in a start tag's source text."""
    pat = re.compile(r'\s%s(?:\s*=\s*(?:"[^"]*"|\'[^\']*\'|[^\s>]+))?(?=[\s/>])' % re.escape(name))
    tag_text = pat.sub('', tag_text)
    if value is None:
        return tag_text
    close = '/>' if tag_text.endswith('/>') else '>'
    body = tag_text[:-len(close)].rstrip()
    return f'{body} {name}="{_attr(value)}"' + (' />' if close == '/>' else '>')


def _add_class(tag_text, cls):
    m = re.search(r"""\sclass\s*=\s*(?:"([^"]*)"|'([^']*)')""", tag_text)
    have = (m.group(1) if m.group(1) is not None else m.group(2)) if m else ''
    return tag_text if cls in have.split() else _set_attr(tag_text, 'class', (have + ' ' + cls).strip())


def video_embed(url):
    m = YOUTUBE.search(url or '')
    if m:
        return f'https://www.youtube-nocookie.com/embed/{m[1]}'
    m = VIMEO.search(url or '')
    return f'https://player.vimeo.com/video/{m[1]}' if m else None


def _photo(p, path, item=False):
    first = f' data-e-item="{path}"' if item else ''
    return (f'<img{first} data-e-img="{path}" src="{_attr(p["src"])}" alt="{_attr(p["alt"])}"'
            f' loading="lazy" width="{p["w"]}" height="{p["h"]}" />')


def render_block(b, p):
    """One block at content path p. Blocks with nothing to show yet render as nothing."""
    t, text = b.get('t'), (b.get('text') or '')
    if t in ('h', 'p', 'btn', 'quote') and not text.strip():
        return ''
    if t == 'h':
        tag = 'h3' if b.get('size') == 'md' else 'h2'
        return f'<{tag} class="x-b x-h" data-b="{p}" data-e="{p}.text">{_esc(text)}</{tag}>'
    if t == 'p':
        return f'<p class="x-b x-p" data-b="{p}" data-e="{p}.text">{_esc(text)}</p>'
    if t == 'btn':
        style = 'outline' if b.get('style') == 'outline' else 'solid'
        return (f'<p class="x-b x-btns" data-b="{p}"><a class="x-btn x-btn--{style}" href="{_attr(b.get("href") or "/")}"'
                f' data-e="{p}.text" data-e-href="{p}.href">{_esc(text)}</a></p>')
    if t == 'img':
        return f'<figure class="x-b x-img" data-b="{p}">{_photo(b["photo"], f"{p}.photo")}</figure>' if b.get('photo') else ''
    if t == 'gallery':
        photos = b.get('photos') or []
        imgs = ''.join(_photo(ph, f'{p}.photos.{i}', True) for i, ph in enumerate(photos))
        return f'<div class="x-b x-gallery" data-b="{p}" data-e-list="{p}.photos">{imgs}</div>' if photos else ''
    if t == 'list':
        items = b.get('items') or []
        lis = ''.join(f'<li data-e-item="{p}.items.{i}" data-e="{p}.items.{i}">{_esc(x)}</li>' for i, x in enumerate(items))
        return f'<ul class="x-b x-list" data-b="{p}" data-e-list="{p}.items">{lis}</ul>' if items else ''
    if t == 'quote':
        return (f'<blockquote class="x-b x-quote" data-b="{p}"><p data-e="{p}.text">{_esc(text)}</p>'
                f'<cite data-e="{p}.by">{_esc(b.get("by") or "")}</cite></blockquote>')
    if t == 'video':
        src = video_embed(b.get('url'))
        return (f'<div class="x-b x-video" data-b="{p}" data-e-video="{p}.url"><iframe src="{src}" title="Video" loading="lazy"'
                ' allow="accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture" allowfullscreen>'
                '</iframe></div>') if src else ''
    if t == 'hr':
        return f'<hr class="x-b x-hr" data-b="{p}" />'
    return ''


def render_blocks(path, blocks, cls):
    inner = ''.join(render_block(b, f'{path}.{i}') for i, b in enumerate(blocks))
    return f'<div class="{cls}" data-e-blocks="{path}">{inner}</div>'


def render_section(sid, s):
    style = s.get('style') if s.get('style') in STYLES else 'light'
    cols = s.get('cols') or [[]]
    inner = ''.join(render_blocks(f'free.sections.{sid}.cols.{c}', col, 'x-col') for c, col in enumerate(cols))
    return (f'<section class="x-sec" data-s="{sid}" data-style="{style}" data-cols="{len(cols)}">'
            f'<div class="x-wrap"><div class="x-cols">{inner}</div></div></section>')


def section_order(orig, layout, custom):
    """The page's sections in the client's order. Template sections the client's order doesn't
    mention (added to the site later) go after the section they followed in the template."""
    if not layout:
        return list(orig)
    out = []
    for sid in layout:
        if sid not in out and (sid in orig or sid in custom):
            out.append(sid)
    for i, sid in enumerate(orig):
        if sid in out:
            continue
        prev = next((o for o in reversed(orig[:i]) if o in out), None)
        out.insert(out.index(prev) + 1 if prev else 0, sid)
    return out


def strip_html(key, photos):
    imgs = ''.join(
        f'<img data-e-item="free.add.{key}.{i}" data-e-img="free.add.{key}.{i}" src="{_attr(p["src"])}" alt="{_attr(p["alt"])}"'
        f' loading="lazy" width="{p["w"]}" height="{p["h"]}" />' for i, p in enumerate(photos))
    return f'\n<div class="x-photos" data-e-list="free.add.{key}">{imgs}</div>'


def mark_page(doc, page, free):
    """Returns the page with edit markers added and the client's free edits applied."""
    texts, imgs, adds = free.get('text', {}), free.get('img', {}), free.get('add', {})
    hide, hrefs, blocks = free.get('hide', {}), free.get('href', {}), free.get('blocks', {})
    customs, layout = free.get('sections', {}), (free.get('layout') or {}).get(page)
    assert '<!--x-sec:' not in doc
    scan = Scan(doc)
    seen = {}
    edits = []  # (start, end, replacement); never overlapping
    anchors = {}  # key -> node
    tags = {}  # node -> new start-tag text

    def tag(n):
        return tags.get(n, doc[n.start:n.tag_end])

    def unique(base):
        n = seen.get(base, 0)
        seen[base] = n + 1
        return base if n == 0 else f'{base}-{n}'

    # The page's sections (main > section) can be removed and put in another order.
    main = next((n for n in scan.nodes if n.tag == 'main' and not n.skip), None)
    secs = [n for n in scan.nodes if main and n.tag == 'section' and n.parent is main]
    sec_keys = []
    if main:
        tags[main] = _set_attr(tag(main), 'data-page', page)
    for n in secs:
        key = unique('s' + _hash(page, doc[n.start:n.tag_end]))
        sec_keys.append(key)
        t = _set_attr(tag(n), 'data-s', key)
        tags[n] = _add_class(t, 'x-gone') if hide.get(key) else t

    for n in scan.nodes:
        if n.skip or n.in_e:
            continue
        scope = '*' if n.shared else page
        tag_text = tag(n)
        if n.tag == 'img':
            if 'data-e-img' in n.attrs:
                key = unique('e' + _hash(scope, 'img', n.attrs['data-e-img']))
            elif n.attrs.get('src'):
                key = unique('p' + _hash(scope, n.attrs['src']))
                if key in imgs and imgs[key] is None:
                    tag_text = _add_class(tag_text, 'x-gone')
                elif key in imgs:
                    v = imgs[key]
                    for a, val in (('srcset', None), ('src', v['src']), ('alt', v['alt']), ('width', str(v['w'])), ('height', str(v['h']))):
                        tag_text = _set_attr(tag_text, a, val)
                tag_text = _set_attr(tag_text, 'data-e-img', f'free.img.{key}')
            else:
                continue
        elif 'data-e' in n.attrs:
            key = unique('e' + _hash(scope, n.attrs['data-e']))
        else:
            own = [r for r in n.runs if doc[r[0]:r[1]].strip()]
            if not own:
                continue
            original = _norm(''.join(doc[s:e] for s, e in n.runs))
            key = unique('k' + _hash(scope, n.tag, original))
            if key in texts:
                new = texts[key]
                first, rest = own[0], own[1:]
                raw = doc[first[0]:first[1]]
                lead = raw[:len(raw) - len(raw.lstrip())]
                trail = raw[len(raw.rstrip()):]
                edits.append((first[0], first[1], lead + _esc(new) + trail))
                edits.extend((s, e, ' ' if doc[s:e][:1].isspace() or doc[s:e][-1:].isspace() else '') for s, e in rest)
                href = n.attrs.get('href') or ''
                digits = re.sub(r'\D', '', new)
                if href.startswith('tel:') and len(digits) in (10, 11):
                    tag_text = _set_attr(tag_text, 'href', 'tel:+' + (digits if len(digits) == 11 else '1' + digits))
            tag_text = _set_attr(_set_attr(tag_text, 'data-e', f'free.text.{key}'), 'data-e-fmt', 'own')
        if hide.get(key):
            tag_text = _add_class(tag_text, 'x-gone')
        if n.tag == 'a' and key in hrefs:
            tag_text = _set_attr(tag_text, 'href', hrefs[key])
        tags[n] = _set_attr(tag_text, 'data-x', key)
        anchors[key] = n

    for n, t in tags.items():
        edits.append((n.start, n.tag_end, t))

    # Added photos and blocks go after the nearest block around their spot, in page order.
    after = {}  # block node -> [(anchor start, html)]
    for key, n in anchors.items():
        add = (strip_html(key, adds[key]) if adds.get(key) else '') + (
            '\n' + render_blocks(f'free.blocks.{key}', blocks[key], 'x-blocks') if blocks.get(key) else '')
        if not add:
            continue
        block = n if n.tag not in VOID else n.parent
        while block and block.tag not in BLOCK:
            block = block.parent
        if block and block.tag != 'section':
            after.setdefault(block, []).append((n.start, add))
    for block, items in after.items():
        edits.append((block.end, block.end, ''.join(h for _, h in sorted(items))))

    # A new section order: mark where each section's stretch of the page starts, then reassemble.
    if secs and layout:
        starts = [main.tag_end] + [n.end for n in secs[:-1]]
        edits += [(p, p, f'<!--x-sec:{i}-->') for i, p in enumerate(starts)]
        edits.append((secs[-1].end, secs[-1].end, '<!--x-sec:end-->'))

    out, last = [], len(doc)
    # Same-position inserts keep their order: sort is stable and we build back to front.
    for s, e, rep in sorted(edits, key=lambda x: (x[0], x[1]), reverse=True):
        assert e <= last, (s, e, last)
        out.append(doc[e:last])
        out.append(rep)
        last = s
    out.append(doc[:last])
    out = ''.join(reversed(out))
    if '<!--x-sec:' not in out:
        return out
    bits = MARK.split(out)  # prefix, '0', stretch, '1', stretch, ..., 'end', rest of the page
    stretches = dict(zip(sec_keys, bits[2:-2:2]))
    order = section_order(sec_keys, layout, customs)
    body = ''.join(stretches[s] if s in stretches else '\n\n    ' + render_section(s, customs[s]) for s in order)
    return bits[0] + body + bits[-1]

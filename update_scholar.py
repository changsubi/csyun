#!/usr/bin/env python3
"""Refresh scholar.json, the Google Scholar "Cited by" numbers shown on the CV page.

Keep this file beside index.html and run it there:

    python3 update_scholar.py                      # one request to the profile page, writes scholar.json
    python3 update_scholar.py --from-file page.html  # no network: parse a profile page saved from a browser

To refresh automatically, schedule it (crontab -e), for example every Monday 09:15:

    15 9 * * 1  /usr/bin/python3 /path/to/update_scholar.py >> /path/to/update_scholar.log 2>&1

What it does and does not do
  * Google Scholar has no API. Its robots.txt allows automated clients on profile pages
    (/citations?user=...), and that single page is all this script requests: robots.txt
    first, then the profile, once per run, under its own User-Agent.
  * No retries and no workarounds. If robots.txt stops allowing the page, or Scholar
    answers with a CAPTCHA, an error, or a page this script cannot read, it prints why
    and exits with status 1, leaving the existing scholar.json untouched.

Standard library only (Python 3.8+).
"""
import argparse
import datetime
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.request
from html.parser import HTMLParser

USER = "DDiXV48AAAAJ"
BASE = "https://scholar.google.com"
AGENT = "cv-scholar-refresh"
USER_AGENT = AGENT + "/1.0 (personal CV page; one profile request per run)"
TIMEOUT = 20


class Stop(Exception):
    """A reason to give up without touching scholar.json."""


# ---------------------------------------------------------------- robots.txt (RFC 9309)

def _rule_matches(pattern, path):
    """robots.txt path pattern: '*' matches any run of characters, a trailing '$' anchors the end."""
    anchored = pattern.endswith("$")
    parts = (pattern[:-1] if anchored else pattern).split("*")
    regex = ".*".join(re.escape(p) for p in parts) + ("$" if anchored else "")
    return re.match(regex, path) is not None


def robots_allows(robots_txt, path, agent=AGENT):
    """True if `path` may be fetched: the group naming this agent, else the '*' group; within it the
    longest matching rule wins and Allow wins a tie (not first-match, which urllib.robotparser uses)."""
    groups, agents, rules, in_rules = [], [], [], False
    for raw in robots_txt.splitlines():
        line = raw.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        field, value = (s.strip() for s in line.split(":", 1))
        field = field.lower()
        if field == "user-agent":
            if in_rules:                       # a user-agent line after rules starts a new group
                groups.append((agents, rules))
                agents, rules, in_rules = [], [], False
            agents.append(value.lower())
        elif field in ("allow", "disallow"):
            in_rules = True
            if value:                          # an empty Disallow restricts nothing
                rules.append((field == "allow", value))
    groups.append((agents, rules))
    named = [r for a, r in groups if any(x != "*" and x in agent.lower() for x in a)]
    chosen = named or [r for a, r in groups if "*" in a]
    best = (-1, True)                          # (pattern length, allowed); no matching rule means allowed
    for rules in chosen:
        for allowed, pattern in rules:
            if _rule_matches(pattern, path):
                best = max(best, (len(pattern), allowed))
    return best[1]


# ---------------------------------------------------------------- fetching

def _get(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "en"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.geturl(), resp.read().decode(charset, errors="replace")


def fetch_profile(user):
    path = "/citations?user=%s&hl=en" % user
    try:
        _, robots = _get(BASE + "/robots.txt")
    except urllib.error.HTTPError as e:
        if not 400 <= e.code < 500:            # RFC 9309: 4xx means no restrictions, anything else means stay out
            raise Stop("robots.txt could not be read (HTTP %d); not fetching the profile" % e.code)
        robots = ""
    except (urllib.error.URLError, OSError) as e:
        raise Stop("robots.txt could not be read (%s); not fetching the profile" % getattr(e, "reason", e))
    if not robots_allows(robots, path):
        raise Stop("robots.txt no longer allows %s for automated clients; not fetching it.\n"
                   "Save the profile page from a browser and use --from-file instead." % path)
    try:
        final_url, html = _get(BASE + path)
    except urllib.error.HTTPError as e:
        raise Stop("Scholar refused the request (HTTP %d). Not retrying; try again another day, "
                   "or save the page from a browser and use --from-file." % e.code)
    except (urllib.error.URLError, OSError) as e:
        raise Stop("could not reach Scholar (%s)" % getattr(e, "reason", e))
    if "/sorry/" in final_url or "gs_captcha" in html or 'id="captcha-form"' in html:
        raise Stop("Scholar answered with a CAPTCHA page. Not retrying; try again another day, "
                   "or save the page from a browser and use --from-file.")
    return html


# ---------------------------------------------------------------- parsing

class Profile(HTMLParser):
    """Collects the 'Cited by' table and the citations-per-year bars of a profile page.

    Table:  <th class="gsc_rsb_sth">Since 2021</th> ... <td class="gsc_rsb_std">57</td> (x6:
            citations, h-index, i10-index, each as All then Since)
    Chart:  <span class="gsc_g_t">2019</span> per year, and per bar
            <a class="gsc_g_a" style="...;z-index:3"><span class="gsc_g_al">12</span></a>,
            where z-index counts years back from the latest (1 = latest). A year without
            citations has no bar, which is why the z-index is needed to place the others.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.headers, self.cells, self.years, self.bars = [], [], [], []
        self._tag = self._sink = self._text = None
        self._z = None

    def _open(self, tag, sink, extra=None):
        self._tag, self._sink, self._text, self._extra = tag, sink, [], extra

    def handle_starttag(self, tag, attrs):
        if self._tag:
            return
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if tag == "th" and "gsc_rsb_sth" in classes:
            self._open(tag, self.headers)
        elif tag == "td" and "gsc_rsb_std" in classes:
            self._open(tag, self.cells)
        elif tag == "span" and "gsc_g_t" in classes:
            self._open(tag, self.years)
        elif tag == "a" and "gsc_g_a" in classes:
            m = re.search(r"z-index\s*:\s*(\d+)", a.get("style") or "")
            self._z = int(m.group(1)) if m else 0
        elif tag == "span" and "gsc_g_al" in classes and self._z is not None:
            self._open(tag, self.bars, self._z)

    def handle_data(self, data):
        if self._tag:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == self._tag:
            text = "".join(self._text).strip()
            self._sink.append(text if self._extra is None else (self._extra, text))
            self._tag = None
        elif tag == "a":
            self._z = None


def _int(text):
    digits = re.sub(r"[^\d]", "", text)        # tolerate thousands separators
    if not digits:
        raise Stop("expected a number in the Cited by box, found %r" % text)
    return int(digits)


def parse_profile(html, today=None):
    page = Profile()
    page.feed(html)
    if len(page.cells) != 6:
        raise Stop("this does not look like a Scholar profile page: found %d of the 6 numbers of the "
                   "'Cited by' table (blocked request, or the page layout changed)" % len(page.cells))
    c_all, c_since, h_all, h_since, i_all, i_since = (_int(t) for t in page.cells)
    since_year = None
    for text in page.headers:
        m = re.search(r"(?:19|20)\d{2}", text)
        if m:
            since_year = int(m.group(0))
    years = [_int(t) for t in page.years]
    per_year = {y: 0 for y in years}
    if any(z == 0 for z, _ in page.bars):      # bars without a z-index: only usable if none is missing
        if len(page.bars) != len(years):
            raise Stop("cannot tell which year each bar of the chart belongs to (page layout changed)")
        for year, (_, text) in zip(years, page.bars):
            per_year[year] = _int(text)
    else:
        for z, text in page.bars:
            if not 1 <= z <= len(years):
                raise Stop("a bar of the chart points outside its year axis (page layout changed)")
            per_year[years[-z]] = _int(text)
    data = {
        "asOf": (today or datetime.date.today()).isoformat(),
        "sinceYear": since_year,
        "citations": {"all": c_all, "since": c_since},
        "hIndex": {"all": h_all, "since": h_since},
        "i10Index": {"all": i_all, "since": i_since},
        "perYear": {str(y): per_year[y] for y in sorted(per_year)},
    }
    notes = []
    if since_year and years:
        recent = sum(n for y, n in per_year.items() if y >= since_year)
        if recent != c_since:
            notes.append("note: the chart adds up to %d citations since %d, the table says %d - "
                         "compare the per-year numbers with the profile page" % (recent, since_year, c_since))
    if sum(per_year.values()) > c_all:
        notes.append("note: the chart adds up to more citations than the total - "
                     "compare the per-year numbers with the profile page")
    return data, notes


# ---------------------------------------------------------------- output

def write_json(path, data):
    text = json.dumps(data, indent=2) + "\n"
    folder = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".scholar-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)                  # readers see the old file or the new one, never half of either
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def summary(data):
    since = "Since %s" % data["sinceYear"] if data["sinceYear"] else "Since"
    rows = [("Citations", data["citations"]), ("h-index", data["hIndex"]), ("i10-index", data["i10Index"])]
    lines = ["%-10s %8s %12s" % ("", "All", since)]
    lines += ["%-10s %8d %12d" % (name, v["all"], v["since"]) for name, v in rows]
    lines.append("Per year:  " + ("  ".join("%s: %d" % kv for kv in data["perYear"].items()) or "(no chart on the page)"))
    return "\n".join(lines)


def main(argv=None):
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description="Refresh scholar.json from the Google Scholar profile page.")
    ap.add_argument("--user", default=USER, help="Scholar profile id (default: %(default)s)")
    ap.add_argument("--out", default=os.path.join(here, "scholar.json"), help="file to write (default: scholar.json beside this script)")
    ap.add_argument("--from-file", metavar="HTML", help="parse a profile page saved from a browser instead of requesting it")
    ap.add_argument("--dry-run", action="store_true", help="print the numbers without writing the file")
    args = ap.parse_args(argv)
    try:
        if args.from_file:
            with open(args.from_file, encoding="utf-8", errors="replace") as f:
                html = f.read()
        else:
            if not re.fullmatch(r"[\w-]{6,32}", args.user):
                raise Stop("--user must be the id from the profile URL (letters, digits, - and _)")
            html = fetch_profile(args.user)
        data, notes = parse_profile(html)
    except Stop as e:
        print("update_scholar: %s\nscholar.json was left as it was." % e, file=sys.stderr)
        return 1
    print(summary(data))
    for note in notes:
        print(note, file=sys.stderr)
    if args.dry_run:
        print("(dry run: nothing written)")
    else:
        write_json(args.out, data)
        print("wrote %s (as of %s)" % (args.out, data["asOf"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())

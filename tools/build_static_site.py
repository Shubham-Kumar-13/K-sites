#!/usr/bin/env python3
"""
Build the static K-Sites website for GitHub Pages.

The pages are rendered from the same Flask templates the local app uses, so there is one
source for the interface.

By default the analysis runs in each visitor's browser, so no separate backend is required.
Use --api-base only when you want the pages to call a remote Flask backend (for example a
lab server or a hosted Hugging Face Space).

    python tools/build_static_site.py --out site                                  # analysis in the browser
    python tools/build_static_site.py --api-base https://your-backend.example.com --out site   # separate backend

The browser version also needs the KEGG data files and the measured knockout evidence:
    python tools/build_kegg_data.py --out site/kegg-data
    python tools/build_evidence_data.py --out site/evidence-data
Only Jinja2 is needed; the K-Sites analysis code is not imported.
"""

import argparse
import importlib.util
import json
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

import jinja2

ROOT = Path(__file__).resolve().parent.parent
WEBAPP = ROOT / "webapp"

# Pages built from templates: output file -> (template, needs the help content)
PAGES = {
    "index.html": ("index.html", False),
    "jobs.html": ("jobs.html", False),
    "help.html": ("help.html", True),
    "results.html": ("results.html", False),
}
# The sign-in page is only needed when a separate backend with an access code is used
REMOTE_ONLY_PAGES = {"login.html": ("hosted_login.html", False)}

# Site-absolute links in the templates -> the static page that replaces them
LINKS = {
    '"/"': '"index.html"',
    '"/jobs"': '"jobs.html"',
    '"/help"': '"help.html"',
    '"/validation"': '"validation.html"',
    '"/profile"': '"#"',
    '"/logout"': '"login.html"',
}


def load_help_content():
    """webapp/utils/help_content.py is plain data, so it is loaded without the Flask app."""
    spec = importlib.util.spec_from_file_location("help_content", WEBAPP / "utils" / "help_content.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_markdown_renderer():
    """webapp/utils/markdown_lite.py has no dependencies, so it is loaded without the Flask app."""
    spec = importlib.util.spec_from_file_location("markdown_lite", WEBAPP / "utils" / "markdown_lite.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.render


def make_environment():
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(WEBAPP / "templates")),
        autoescape=jinja2.select_autoescape(["html"]),
    )

    def url_for(endpoint, **values):
        if endpoint == "static":
            return "static/" + values["filename"]
        raise ValueError(f"The static site has no route named {endpoint!r}")

    env.globals.update(url_for=url_for, session={}, get_flashed_messages=lambda **kwargs: [])
    return env


def rewrite_links(html: str) -> str:
    """Point the app's absolute links (/jobs, /help#x, ...) at the static pages."""
    for old, new in LINKS.items():
        html = html.replace(f"href={old}", f"href={new}")
    # in-page anchors on the help page, e.g. href="/help#pleiotropy"
    html = re.sub(r'href="/help#', 'href="help.html#', html)
    # query-string links back to the home page, e.g. href="/?rerun=1&..."
    html = re.sub(r'href="/\?', 'href="index.html?', html)
    return html


def placeholder_job():
    """The results page ships empty; its script fills it in from ?job=<id>."""
    return {
        "id": "", "status": "pending", "current_step": "Loading...", "progress_percent": 0,
        "estimated_completion": None, "user_email": None, "error_message": "",
        "organism": "", "taxid": "", "go_term": "", "go_term_name": None, "max_genes": "",
        "max_pleiotropy": "", "evidence_filter": "", "predict_phenotypes": False, "rag_mode": "off",
        "selected_databases": None, "total_genes_found": None, "genes_processed": None,
    }


class _RequestMock:
    """Minimal request stand-in so templates can test request.endpoint."""
    def __init__(self, endpoint: str):
        self.endpoint = endpoint


def build(api_base: str, out: Path) -> list:
    """
    Build the site.

    With an ``api_base`` the pages talk to a separate backend that needs an access code.
    With ``api_base`` empty (the default) the analysis runs in each visitor's browser.
    """
    browser_mode = not api_base
    pages = dict(PAGES) if browser_mode else {**PAGES, **REMOTE_ONLY_PAGES}
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)

    env = make_environment()
    help_content = load_help_content()
    written = []

    # Map built page filename -> the Flask endpoint base.html checks.
    endpoint_map = {
        "index.html": "index",
        "jobs.html": "jobs",
        "help.html": "help",
        "results.html": "results",
        "validation.html": "validation",
        "login.html": "login",
    }

    for filename, (template_name, needs_help) in pages.items():
        context = {
            "hosted_build": True,
            "browser_build": browser_mode,
            "user_name": "",
            "job": placeholder_job(),
            "request": _RequestMock(endpoint_map.get(filename, "")),
        }
        if needs_help:
            context.update(
                analytical_terms=help_content.ANALYTICAL_TERMS,
                methodology_sections=help_content.METHODOLOGY_SECTIONS,
                faq_items=help_content.FAQ_ITEMS,
            )
        html = rewrite_links(env.get_template(template_name).render(**context))
        (out / filename).write_text(html, encoding="utf-8")
        written.append(filename)

    # The validation page: VALIDATION.md (how the knockout evidence was checked) as a page of the site
    report = ROOT / "VALIDATION.md"
    body = load_markdown_renderer()(report.read_text(encoding="utf-8")) if report.exists() else \
        "<p>The validation report has not been generated yet (run tools/evaluate_knockout_evidence.py).</p>"
    context = {
        "hosted_build": True,
        "browser_build": browser_mode,
        "user_name": "",
        "job": placeholder_job(),
        "validation_html": body,
        "request": _RequestMock("validation"),
    }
    (out / "validation.html").write_text(rewrite_links(env.get_template("validation.html").render(**context)), encoding="utf-8")
    written.append("validation.html")

    shutil.copytree(WEBAPP / "static", out / "static")
    config = {"mode": "browser", "keggBase": "kegg-data/", "evidenceBase": "evidence-data/"} if browser_mode else {"apiBase": api_base.rstrip("/")}
    (out / "config.js").write_text("window.KSITES_CONFIG = " + json.dumps(config) + ";\n", encoding="utf-8")
    (out / ".nojekyll").write_text("", encoding="utf-8")
    (out / "robots.txt").write_text(
        "User-agent: *\n"
        "Disallow: /login.html\n"
        "Disallow: /hosted_login.html\n"
        "Allow: /\n"
        "Sitemap: https://shubham-kumar-13.github.io/K-sites/sitemap.xml\n",
        encoding="utf-8",
    )
    (out / "google6476bc09a78d2d3c.html").write_text(
        "google-site-verification: google6476bc09a78d2d3c.html", encoding="utf-8"
    )
    sitemap = build_sitemap()
    (out / "sitemap.xml").write_text(sitemap, encoding="utf-8")
    (out / "404.html").write_text(
        '<!DOCTYPE html><meta charset="utf-8"><meta http-equiv="refresh" content="0; url=index.html">'
        '<title>K-Sites</title><p>Page not found. <a href="index.html">Go to K-Sites</a>.</p>',
        encoding="utf-8",
    )
    written += ["config.js", "static/", ".nojekyll", "robots.txt",
                "google6476bc09a78d2d3c.html", "sitemap.xml", "404.html"]
    return written


def build_sitemap():
    """Generate a sitemap.xml for the public GitHub Pages site."""
    base = "https://shubham-kumar-13.github.io/K-sites"
    pages = [
        ("", "1.00", "weekly"),
        ("help.html", "0.80", "monthly"),
        ("jobs.html", "0.60", "monthly"),
        ("results.html", "0.60", "monthly"),
        ("validation.html", "0.40", "monthly"),
    ]
    today = datetime.now().strftime("%Y-%m-%d")
    urls = "\n".join(
        f"  <url>\n"
        f"    <loc>{base}/{path}</loc>\n"
        f"    <lastmod>{today}</lastmod>\n"
        f"    <changefreq>{freq}</changefreq>\n"
        f"    <priority>{priority}</priority>\n"
        f"  </url>"
        for path, priority, freq in pages
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{urls}\n"
        "</urlset>\n"
    )


def main():
    parser = argparse.ArgumentParser(description="Build the static K-Sites website for GitHub Pages.")
    parser.add_argument("--api-base", default="",
                        help="Address of a separate K-Sites backend (needs an access code). Leave out to run the "
                             "analysis in each visitor's browser (default).")
    parser.add_argument("--out", default="site", help="Output folder (default: site)")
    args = parser.parse_args()

    if args.api_base and not re.match(r"^https?://", args.api_base):
        sys.exit("--api-base must start with http:// or https://")

    out = Path(args.out)
    written = build(args.api_base, out)
    mode = f"separate backend {args.api_base}" if args.api_base else "analysis runs in the visitor's browser"
    print(f"Built the K-Sites site in {out.resolve()} ({mode})")
    for name in written:
        print(f"  {name}")


if __name__ == "__main__":
    main()

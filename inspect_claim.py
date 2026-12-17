import json
from playwright.sync_api import sync_playwright

JS = """
() => {
  const txt = s => (s || '').replace(/\\s+/g, ' ').trim();
  const vis = el => !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
  const sel = el => {
    if (el.id) return '#' + CSS.escape(el.id);
    const tag = el.tagName.toLowerCase();
    if (el.getAttribute('name')) return `${tag}[name="${el.getAttribute('name')}"]`;
    if (el.getAttribute('formcontrolname')) return `${tag}[formcontrolname="${el.getAttribute('formcontrolname')}"]`;
    return tag;
  };
  const label = el => {
    if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) return txt(l.innerText); }
    const w = el.closest('label'); if (w) return txt(w.innerText);
    return txt(el.getAttribute('aria-label'));
  };
  const out = [];
  document.querySelectorAll('input, select, textarea, button, [role="combobox"], mat-select, ng-select').forEach(el => {
    const t = (el.getAttribute('type') || '').toLowerCase();
    const o = {
      tag: el.tagName.toLowerCase(), type: t || null,
      kind: t === 'file' ? 'file_upload' : el.tagName === 'BUTTON' || ['submit','button'].includes(t) ? 'button' : 'field',
      label: label(el), name: el.getAttribute('name'), id: el.id || null,
      placeholder: el.getAttribute('placeholder'), text: txt(el.innerText || el.value),
      required: !!el.required, disabled: !!el.disabled, visible: vis(el), selector: sel(el),
    };
    if (o.tag === 'select') o.options = [...el.options].map(x => ({value: x.value, text: txt(x.text)}));
    out.push(o);
  });
  return out;
}
"""

with sync_playwright() as p:
    browser = p.chromium.launch(headless=False)
    context = browser.new_context(storage_state="bridgestone_auth.json")
    page = context.new_page()
    page.goto("https://ebridge2.bridgestone.co.in/")

    print("Navigate to the Warranty Claim form, then click Resume in the Playwright Inspector.")
    page.pause()

    result = {"url": page.url, "title": page.title(), "frames": []}
    for frame in page.frames:
        try:
            els = frame.evaluate(JS)
        except Exception as e:
            print(f"Skipped frame {frame.url}: {e}")
            els = []
        result["frames"].append({"frame_url": frame.url, "elements": els})

    with open("form_fields.json", "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)

    print(f"\nPage: {result['title']} ({result['url']})")
    for fr in result["frames"]:
        print(f"\n=== frame: {fr['frame_url']} ===")
        for e in fr["elements"]:
            if not e["visible"]:
                continue
            name = e["label"] or e["text"] or e["placeholder"] or e["name"] or e["id"] or ""
            print(f"  [{e['kind']}/{e['type'] or e['tag']}] {name!r} -> {e['selector']}")
    print("\nSaved to form_fields.json")
    browser.close()

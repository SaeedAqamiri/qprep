#!/usr/bin/env node
/*
 * latex2omml.js - convert a JSON list of LaTeX strings to Word OMML.
 *
 * Reads JSON from stdin:  { "items": ["\\frac{8}{5}", "x^2", ...] }
 * Writes JSON to stdout:  { "items": ["<m:oMath ...>...</m:oMath>", ...] }
 *
 * KaTeX renders LaTeX to MathML; mathml2omml turns that into the Word
 * equation format (OMML), which python-docx can embed as a native, editable
 * Word equation. Both libs are vendored under static/omml/ so this works
 * offline.
 */
const path = require("path");
const katex = require(path.join(__dirname, "..", "static", "omml", "katex.min.js"));
const { mml2omml } = require(path.join(__dirname, "..", "static", "omml", "mathml2omml.cjs.js"));

function latexToOmml(latex) {
  try {
    const html = katex.renderToString(latex, { output: "mathml", throwOnError: false });
    // pull out just the <math>...</math> element; mathml2omml does not like the wrapper
    const m = html.match(/<math[\s\S]*?<\/math>/);
    const mathml = m ? m[0] : html;
    return mml2omml(mathml);
  } catch (e) {
    return null;
  }
}

let data = "";
process.stdin.on("data", (c) => (data += c));
process.stdin.on("end", () => {
  let payload;
  try {
    payload = JSON.parse(data);
  } catch (e) {
    process.stdout.write(JSON.stringify({ error: "bad input json" }));
    return;
  }
  const items = (payload.items || []).map((s) => latexToOmml(s));
  process.stdout.write(JSON.stringify({ items }));
});

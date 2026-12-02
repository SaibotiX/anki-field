// Minimal Anki card-template renderer: {{Field}}, {{#Field}}..{{/Field}}, {{^Field}}..{{/Field}},
// {{text:Field}}, {{FrontSide}}, {{Tags}}, {{Card}}, {{Deck}}. Used by the preview page.
(function (root) {
  function stripHtml(s) { return String(s || "").replace(/<[^>]+>/g, "").replace(/&nbsp;/g, " ").trim(); }
  function isSet(v) { return stripHtml(v) !== ""; }
  function render(tpl, fields, special) {
    special = special || {};
    var re = /\{\{([#^\/]?)\s*([^}]*?)\s*\}\}/g;
    var stack = [{ buf: "", type: null, name: null }], last = 0, m;
    function value(name) {
      if (name === "FrontSide") return special.FrontSide || "";
      if (name === "Tags") return special.Tags || "";
      if (name === "Card") return special.Card || "";
      if (name === "Deck") return special.Deck || "";
      if (name === "Subdeck") return (special.Deck || "").split("::").pop();
      var mm = /^text:(.*)$/.exec(name);
      if (mm) return stripHtml(fields[mm[1]]);
      return fields[name] != null ? fields[name] : "";
    }
    while ((m = re.exec(tpl)) !== null) {
      stack[stack.length - 1].buf += tpl.slice(last, m.index);
      last = re.lastIndex;
      var kind = m[1], name = m[2];
      if (kind === "#" || kind === "^") stack.push({ buf: "", type: kind, name: name });
      else if (kind === "/") {
        var sec = stack.pop();
        var v = name === "Tags" ? special.Tags : value(sec.name);
        var show = sec.type === "#" ? isSet(v) : !isSet(v);
        if (show) stack[stack.length - 1].buf += sec.buf;
      } else stack[stack.length - 1].buf += value(name);
    }
    stack[0].buf += tpl.slice(last);
    return stack[0].buf;
  }
  root.AnkiRender = { render: render, stripHtml: stripHtml };
})(typeof module !== "undefined" ? module.exports : window);

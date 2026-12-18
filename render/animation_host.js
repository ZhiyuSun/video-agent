(source) => {
  const lines = Object.freeze(source.lines.map(Object.freeze));
  Object.defineProperty(window, "L", { value: lines });
  const markup = document.querySelector("main");
  const ns = "http://www.w3.org/2000/svg";
  const stage = document.createElementNS(ns, "svg");
  stage.setAttribute("viewBox", "0 0 1088 536");
  stage.style.height = "100%";
  markup.replaceChildren(stage);

  const tags = new Set(["g", "path", "rect", "circle", "ellipse", "line", "polyline", "polygon", "text"]);
  const attributes = new Set(("x y x1 y1 x2 y2 cx cy r rx ry width height d points transform opacity " +
    "fill stroke stroke-width stroke-dasharray stroke-dashoffset stroke-linecap stroke-linejoin fill-opacity stroke-opacity " +
    "text-anchor dominant-baseline class").split(" "));
  const colors = /^(none|currentColor|var\(--(paper|ink|guide|fill|line|accent|muted)\))$/;
  const parser = new DOMParser();
  let worker;
  let workerError;

  window.restartAnimation = () => {
    worker?.terminate();
    workerError = null;
    stage.replaceChildren();
    const program = `"use strict";
      const L = Object.freeze(${JSON.stringify(lines)}.map(Object.freeze));
      function render(t) {
        ${source.body}
      }
      self.onmessage = ({data: t}) => self.postMessage(render(t));
    `;
    const url = URL.createObjectURL(new Blob([program], {type: "text/javascript"}));
    worker = new Worker(url);
    worker.addEventListener("error", event => {
      event.preventDefault();
      workerError = event.message || "Worker 编译或执行失败";
    });
    URL.revokeObjectURL(url);
  };

  function requestFrame(t) {
    return new Promise((resolve, reject) => {
      if (workerError) {
        reject(new Error(workerError));
        return;
      }
      const timeout = setTimeout(() => {
        worker.terminate();
        reject(new Error("render(t) 超过 2 秒"));
      }, 2000);
      worker.onmessage = ({data}) => { clearTimeout(timeout); resolve(data); };
      worker.onerror = event => {
        event.preventDefault();
        clearTimeout(timeout);
        reject(new Error(event.message || "Worker 编译或执行失败"));
      };
      worker.postMessage(t);
    });
  }

  window.paintAnimation = async t => {
    const result = await requestFrame(t);
    if (typeof result !== "string" || result.length > 48000) {
      throw new Error("render(t) 必须返回最多 48000 字符的 SVG 片段");
    }
    const parsed = parser.parseFromString(`<svg xmlns="${ns}">${result}</svg>`, "image/svg+xml");
    if (parsed.querySelector("parsererror") || parsed.documentElement.localName !== "svg" || parsed.doctype) {
      throw new Error("返回内容不是有效的 SVG 片段");
    }
    const elements = parsed.documentElement.querySelectorAll("*");
    const large = [];
    const small = [];
    for (const node of elements) {
      if (node.namespaceURI !== ns || !tags.has(node.localName)) {
        throw new Error(`SVG 不支持元素 ${node.localName}`);
      }
      for (const attribute of node.attributes) {
        const {name, value} = attribute;
        if (!attributes.has(name) || (/^(fill|stroke)$/.test(name) && !colors.test(value))) {
          throw new Error(`SVG 不支持属性或属性值 ${name}`);
        }
      }
      if (node.localName === "text") {
        const kind = node.getAttribute("class");
        if (!["large", "small"].includes(kind) || node.children.length) {
          throw new Error("SVG 文字须使用 class=\"large\" 或 class=\"small\"，正文只放文字");
        }
        if (kind === "large") large.push(node.textContent.slice(0, 30));
        else small.push(node.textContent.slice(0, 30));
      }
    }
    const caption = Number(lines.some(line => line.start <= t && t < line.end));
    if (large.length > 1 || small.length + caption > 2) {
      throw new Error("超出每帧文字预算：大字=" + JSON.stringify(large) +
        "；小字=" + JSON.stringify(small) + "；字幕=" + caption +
        "。最多 1 处大字和 2 处小字（含字幕），请删去多余文字元素");
    }
    stage.replaceChildren(...parsed.documentElement.children);
  };
}

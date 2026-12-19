(source) => {
  const lines = Object.freeze(source.lines.map(Object.freeze));
  Object.defineProperty(window, "L", { value: lines });
  // 没有主题的旧产物沿用 scene.html 的历史配色；新产物由宿主应用已校验的全片主题。
  const palette = source.theme?.colors ?? theme.colors;
  const literalColors = new Set(Object.values(palette).map(value => value.toLowerCase()));
  if (source.theme) {
    const fonts = {
      sans: '"PingFang SC", "Noto Sans CJK SC", "Hiragino Sans GB", sans-serif',
      serif: '"Songti SC", "Noto Serif CJK SC", "STSong", serif',
    };
    for (const [name, value] of Object.entries(palette)) {
      document.documentElement.style.setProperty("--" + name, value);
    }
    document.documentElement.style.setProperty("--font", fonts[source.theme.font]);
  }
  const markup = document.querySelector("main");
  const ns = "http://www.w3.org/2000/svg";
  const stage = document.createElementNS(ns, "svg");
  stage.setAttribute("viewBox", "0 0 1088 536");
  if (source.theme) stage.setAttribute("fill", "var(--ink)");
  stage.style.height = "100%";
  markup.replaceChildren(stage);

  const tags = new Set(["g", "path", "rect", "circle", "ellipse", "line", "polyline", "polygon", "text"]);
  const attributes = new Set(("x y x1 y1 x2 y2 cx cy r rx ry width height d points transform opacity " +
    "fill stroke stroke-width stroke-dasharray stroke-dashoffset stroke-linecap stroke-linejoin fill-opacity stroke-opacity " +
    "text-anchor dominant-baseline class").split(" "));
  function allowedColor(value) {
    const lower = value.toLowerCase();
    const role = /^var\(--([a-z][a-z0-9]*)\)$/.exec(value);
    return lower === "none" || lower === "currentcolor" || literalColors.has(lower) ||
      (role !== null && Object.hasOwn(palette, role[1]));
  }
  const parser = new DOMParser();
  let worker;
  let workerError;

  window.restartAnimation = () => {
    worker?.terminate();
    workerError = null;
    stage.replaceChildren();
    const program = `"use strict";
      const L = Object.freeze(${JSON.stringify(lines)}.map(Object.freeze));
      function renderFrame(t) {
        ${source.body}
        // 模型可能返回完整的 render 声明及其前置辅助函数。
        if (typeof render === "function") return render(t);
      }
      self.onmessage = ({data: t}) => self.postMessage(renderFrame(t));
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
    if (typeof result !== "string") {
      throw new Error(`render(t) 必须返回 SVG 字符串，实际返回类型：${typeof result}`);
    }
    if (result.length > 48000) {
      throw new Error(`render(t) 返回了 ${result.length} 字符的 SVG，最多允许 48000 字符，请减少重复元素`);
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
        if (!attributes.has(name)) {
          throw new Error(`SVG 不支持属性或属性值 ${name}`);
        }
        if (/^(fill|stroke)$/.test(name) && !allowedColor(value)) {
          throw new Error(`SVG 不支持属性或属性值 ${name}=${value.slice(0, 80)}，请使用本片 theme 中声明的颜色`);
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

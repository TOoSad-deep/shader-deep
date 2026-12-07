"use strict";

// 图只读取当前发布包内的条目。规划使用其固定的观察副本和正在查看的方案。
(() => {
  const groups = {elements:"画面元素", features:"局部特征", relations:"画面关系", mechanisms:"实现方法", sketches:"整图方案"};
  const types = {E:"画面元素", F:"局部特征", R:"画面关系", M:"实现方法", S:"整图方案"};
  const svgNS = "http://www.w3.org/2000/svg";
  function el(tag, text, cls) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }
  function excerpt(text, limit) {
    const plain = (text || "").replace(/\s+/g," ").trim();
    return plain.length > limit ? plain.slice(0,limit).trimEnd() + "…" : plain;
  }
  function label(row) {
    return row.name || excerpt(row.description,32) || row.id;
  }
  function observationGraph(data) {
    const edges = [];
    for (const element of data.elements) for (const to of element.feature_ids) edges.push({from:element.id,to});
    for (const relation of data.relations) for (const from of relation.participants) edges.push({from,to:relation.id});
    return {columns:[[groups.elements,data.elements],[groups.features,data.features],[groups.relations,data.relations]], edges};
  }
  function planningGraph(data, sketch) {
    const edges = [], used = new Set();
    for (const [target, methods] of Object.entries(sketch.default)) {
      for (const to of methods) { edges.push({from:target,to}); used.add(to); }
    }
    for (const from of used) edges.push({from,to:sketch.id});
    return {columns:[["观察目标",[...data.features,...data.relations]],["默认实现方法",data.mechanisms.filter(m=>used.has(m.id))],[groups.sketches,[sketch]]], edges};
  }

  function acrossFeatureColumn(x, y, u, v, features) {
    const {left, right} = features[0];
    const entry = (x + left) / 2, exit = (right + u) / 2;
    let lane = (y + v) / 2;
    // 优先走两端之间的空白。若穿过特征卡片，就沿较近的行间隙穿过中列。
    const clearance = 2;
    const obstacle = features.find(box => lane > box.top - clearance && lane < box.bottom + clearance);
    if (obstacle) {
      lane = lane < (obstacle.top + obstacle.bottom) / 2 ? obstacle.top - clearance : obstacle.bottom + clearance;
    }
    return `M${x} ${y} C${entry} ${y},${entry} ${lane},${left} ${lane} H${right} C${exit} ${lane},${exit} ${v},${u} ${v}`;
  }

  class StageGraph extends HTMLElement {
    connectedCallback() {
      this.resizer ??= new ResizeObserver(()=>this.draw());
      if (this.map) this.resizer.observe(this.map);
      else if (!this.loading) this.load();
    }
    disconnectedCallback() { this.resizer.disconnect(); }

    async load() {
      this.loading = true;
      this.replaceChildren(el("p","正在读取阶段报告…","tiny"));
      try {
        const read = async ([key, file]) => {
          if (!file) throw new Error("报告缺少" + groups[key] + "文件");
          const rows = await this.readJSON(file);
          if (!Array.isArray(rows)) throw new Error(groups[key] + "文件格式无效");
          return [key,rows];
        };
        this.data = Object.fromEntries(await Promise.all(Object.entries(this.files).map(read)));
        this.records = new Map(Object.values(this.data).flat().map(row=>[row.id,row]));
        this.sketch = this.data.sketches?.[0];
        if (this.data.sketches && !this.sketch) throw new Error("规划包没有整图方案");
        this.show();
      } catch (error) {
        const retry = el("button","重新读取","btn xs secondary");
        retry.onclick = ()=>this.load();
        this.replaceChildren(el("p",error.message,"error"),retry);
      }
    }

    show() {
      this.resizer.disconnect();
      const data = this.data, sketch = this.sketch;
      this.model = sketch ? planningGraph(data,sketch) : observationGraph(data);
      const head = el("div",null,"sg-heading");
      head.append(el("strong",sketch ? "规划概括" : "观察概括"));
      if (data.sketches?.length > 1) {
        const picker = el("select");
        picker.setAttribute("aria-label","查看方案的引用");
        for (const s of data.sketches) picker.add(new Option(s.id+" · "+s.name,s.id));
        picker.value = sketch.id;
        picker.onchange = () => { this.sketch=this.records.get(picker.value); this.selected=this.sketch.id; this.show(); };
        head.append(picker);
      }
      const nameList = data.elements.slice(0,4).map(label).join("、");
      const gist = sketch ? sketch.name : nameList + (data.elements.length > 4 ? "等" : "");
      const relation = data.relations.reduce((best,row)=>!best || row.participants.length>best.participants.length ? row : best,null);
      let readable = (relation || data.features[0])?.description;
      if (sketch) {
        const methods = this.model.columns[1][1];
        readable = methods.length ? "采用" + methods.slice(0,7).map(label).join("、") + (methods.length>7 ? "等方法。" : "。") : sketch.composition;
      }
      const intro = el("div",null,"sg-summary");
      intro.append(head,el("p",gist,"sg-title"),el("p",excerpt(readable,135),"sg-excerpt"));
      if (sketch) {
        const checks = [...(sketch.gaps||[]).map(g=>g.description),...(sketch.risk_probes||[]).map(p=>p.reason)];
        if (checks.length) {
          const details=el("details"), list=el("ul");
          list.append(...checks.map(t=>el("li",t)));
          details.append(el("summary","规划缺口与建议核对项 · "+checks.length),list); intro.append(details);
        }
      }

      const scroll=el("div",null,"sg-scroll");
      this.map=el("div",null,"sg-map");
      this.lines=document.createElementNS(svgNS,"svg"); this.lines.setAttribute("aria-hidden","true");
      this.map.append(this.lines);
      this.buttons=new Map();
      for (const [title,rows] of this.model.columns) {
        const col=el("div",null,"sg-column"), items=el("div",null,"sg-items");
        col.append(el("h4",title+" · "+rows.length),items);
        for (const row of rows) {
          const btn=el("button",null,"sg-node");
          btn.type="button"; btn.dataset.id=row.id; btn.dataset.kind=row.id[0];
          btn.title=row.name || row.description || row.id;
          btn.append(el("small",row.id),el("span",label(row)));
          btn.onclick=()=>this.select(row.id);
          this.buttons.set(row.id,btn); items.append(btn);
        }
        this.map.append(col);
      }
      scroll.append(this.map);
      this.detail=el("article",null,"sg-detail");
      this.replaceChildren(intro,el("h3","阶段全图"),scroll,this.detail);
      const initial=this.buttons.has(this.selected) ? this.selected : sketch?.id || this.buttons.keys().next().value;
      if (initial) this.select(initial);
      else this.detail.textContent="报告中暂无可展示的条目。";
      if (this.isConnected) this.resizer.observe(this.map);
    }

    select(id) {
      this.selected=id;
      const row=this.records.get(id), neighbors=new Set();
      for (const edge of this.model.edges) {
        if (edge.from===id) neighbors.add(edge.to);
        if (edge.to===id) neighbors.add(edge.from);
      }
      for (const [key,btn] of this.buttons) {
        btn.setAttribute("aria-pressed",String(key===id));
        btn.classList.toggle("linked",neighbors.has(key));
      }
      this.draw();
      const text=row.description || row.composition || row.method || row.region || "";
      this.detail.replaceChildren(el("strong",types[id[0]]+" · "+id+"　"+label(row)));
      if (text && text!==label(row)) this.detail.append(el("p",excerpt(text,220)));
      const links=el("div",null,"sg-links");
      if (neighbors.size) links.append(el("span","直接关联","tiny"));
      for(const other of neighbors) {
        const target=this.buttons.get(other);
        if (!target) continue;
        const link=el("button",other+" · "+label(this.records.get(other)),"btn xs secondary");
        link.onclick=()=>{this.select(other);target.focus({preventScroll:true});}; links.append(link);
      }
      if (this.goToPlan && /^[FR]/.test(id)) {
        const next=el("button","在规划全图中查看 "+id,"btn xs secondary");
        next.onclick=()=>this.goToPlan(id);links.append(next);
      }
      const source=el("details");
      source.append(el("summary","查看报告原文 · "+id),el("pre",JSON.stringify(row,null,2),"live-code"));
      this.detail.append(links,source);
    }

    draw() {
      if (!this.map?.isConnected || !this.map.clientWidth) return;
      const bounds=this.map.getBoundingClientRect(), boxes=new Map();
      const features = [];
      for (const [id,button] of this.buttons) {
        const rect = button.getBoundingClientRect();
        const box = {left:rect.left-bounds.left, right:rect.right-bounds.left, top:rect.top-bounds.top, bottom:rect.bottom-bounds.top};
        boxes.set(id,box);
        if (!this.sketch && id.startsWith("F")) features.push(box);
      }
      const paths=[], active=[];
      for (const {from,to} of this.model.edges) {
        const a=boxes.get(from), b=boxes.get(to);
        if (!a || !b) continue;
        const x=a.right, y=(a.top+a.bottom)/2;
        const u=b.left, v=(b.top+b.bottom)/2, mid=(x+u)/2;
        const path=document.createElementNS(svgNS,"path");
        const curve=from.startsWith("E") && to.startsWith("R") && features.length
          ? acrossFeatureColumn(x,y,u,v,features)
          : `M${x} ${y} C${mid} ${y},${mid} ${v},${u} ${v}`;
        path.setAttribute("d",curve);
        if (from===this.selected || to===this.selected) {path.classList.add("lit");active.push(path);}
        else paths.push(path);
      }
      this.lines.replaceChildren(...paths,...active);
    }
  }
  customElements.define("sd-stage-graph",StageGraph);
})();

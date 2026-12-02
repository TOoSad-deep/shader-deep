// 两张原始 PNG 共用画布变换。底板只影响显示，所有读数来自解码后的源图像。
class ShaderInspector extends HTMLElement {
  connectedCallback() {
    if (!this.ui) {
      this.ui=true;
      this.innerHTML=`<div class="viewbar"><div class="modes" aria-label="检视方式">${["并排","卷帘","Diff ×1","Diff ×4"].map((s,i)=>'<button data-mode="'+i+'">'+s+'</button>').join("")}</div>
        <label>底板 <select data-bg><option value="grid">棋盘格</option><option value="dark">暗灰</option><option value="black">黑</option><option value="white">白</option></select></label></div>
        <div class="pixel-surfaces" data-background="grid">${[0,1].map(i=>'<figure><figcaption></figcaption><canvas data-side="'+i+'" tabindex="0" aria-label="图像检视区"></canvas></figure>').join("")}</div>
        <div class="wipe-control" hidden><label>卷帘位置 <input type="range" data-split min="0" max="100" value="50"></label></div>
        <div class="view-tools"><button data-zoom="0.5" aria-label="缩小">−</button><button data-reset>适应画布</button><button data-zoom="2" aria-label="放大">＋</button><span data-scale></span><button data-box aria-pressed="false">框选区域</button></div>
        <output class="pixel-read">将指针移到图上读取像素</output><div class="region-read" hidden><code></code> <button data-copy>复制选区</button><button data-clear>清除</button></div>`;
      this.surfaces=this.querySelector(".pixel-surfaces");
      this.canvases=[...this.querySelectorAll("canvas")];
      this.mode=0;this.split=.5;this.zoom=1;this.cx=.5;this.cy=.5;
      this.addEventListener("click",e=>this.clickTool(e));
      this.querySelector("[data-bg]").onchange=e=>{this.surfaces.dataset.background=e.target.value;};
      this.querySelector("[data-split]").oninput=e=>{this.split=Number(e.target.value)/100;this.paint();};
      for (const canvas of this.canvases) {
        canvas.onwheel=e=>{if(!this.images?.length)return;e.preventDefault();this.scaleBy(e.deltaY<0?1.2:1/1.2,this.position(e));};
        canvas.onpointerdown=e=>this.begin(e);
        canvas.onpointermove=e=>this.move(e);
        canvas.onpointerup=e=>this.end(e);
        canvas.onpointercancel=()=>{this.drag=null;};
        canvas.onkeydown=e=>{
          if(!this.images?.length)return;
          const delta={ArrowRight:[1,0],ArrowLeft:[-1,0],ArrowUp:[0,-1],ArrowDown:[0,1]}[e.key];
          if(!delta)return;
          e.preventDefault();
          this.cx=this.clamp(this.cx+delta[0]*.1/this.zoom);this.cy=this.clamp(this.cy+delta[1]*.1/this.zoom);this.paint();
        };
      }
    }
    this.resize ||= new ResizeObserver(()=>this.paint());
    for(const canvas of this.canvases)this.resize.observe(canvas);
  }
  disconnectedCallback(){this.resize?.disconnect();this.drag=null;}
  clamp(n){return Math.min(1,Math.max(0,n));}
  async load(sources,key){
    if(this.key===key)return;
    const old=this.images?.[0];
    this.key=key;this.images=[];this.paired=false;this.region=null;this.diff=null;this.selecting=false;
    this.querySelector(".pixel-read").textContent="正在读取图像…";this.paint();
    try{
      const images=await Promise.all(sources.map(async s=>{
        const img=new Image();img.src=s.src;await img.decode();
        const canvas=document.createElement("canvas");canvas.width=img.naturalWidth;canvas.height=img.naturalHeight;
        const ctx=canvas.getContext("2d",{willReadFrequently:true});ctx.drawImage(img,0,0);
        return {label:s.label,canvas,ctx,w:canvas.width,h:canvas.height};
      }));
      if(this.key!==key)return;
      if(!old || old.w!==images[0]?.w || old.h!==images[0]?.h){this.zoom=1;this.cx=this.cy=.5;}
      this.images=images;this.paired=images.length===2&&images[0].w===images[1].w&&images[0].h===images[1].h;
      if(!this.paired)this.mode=0;
      this.querySelector(".pixel-read").textContent=images.length===2&&!this.paired?"原图尺寸不同，仅并排查看":"将指针移到图上读取像素";
      this.paint();
    }catch{if(this.key===key)this.querySelector(".pixel-read").textContent="图像解码失败";}
  }
  async clickTool(e){
    const btn=e.target.closest("button");if(!btn)return;
    const d=btn.dataset;
    if("mode" in d){this.mode=Number(d.mode);this.paint();}
    if(d.zoom)this.scaleBy(Number(d.zoom));
    if("reset" in d){this.zoom=1;this.cx=this.cy=.5;this.paint();}
    if("box" in d){this.selecting=!this.selecting;this.paint();}
    if("clear" in d){this.region=null;this.paint();}
    if("copy" in d && this.region){
      const code=this.querySelector(".region-read code");
      try{await navigator.clipboard.writeText(code.textContent);btn.textContent="已复制";}
      catch{const range=document.createRange();range.selectNodeContents(code);getSelection().removeAllRanges();getSelection().addRange(range);btn.textContent="请复制选中文字";}
    }
  }
  scaleBy(f,p){
    const old=this.zoom;this.zoom=Math.min(16,Math.max(.5,old*f));
    if(p){this.cx=this.clamp(p.x/p.img.w-(p.x/p.img.w-this.cx)*old/this.zoom);this.cy=this.clamp(p.y/p.img.h-(p.y/p.img.h-this.cy)*old/this.zoom);}
    this.paint();
  }
  transform(canvas,img){
    const W=canvas.clientWidth,H=canvas.clientHeight;
    const k=Math.min(W/img.w,H/img.h)*this.zoom;
    return {W,H,k,left:W/2-this.cx*img.w*k,top:H/2-this.cy*img.h*k};
  }
  position(e){
    const canvas=e.currentTarget, side=Number(canvas.dataset.side),img=this.images?.[side];if(!img)return null;
    const t=this.transform(canvas,img),r=canvas.getBoundingClientRect();
    return {x:(e.clientX-r.left-t.left)/t.k,y:(e.clientY-r.top-t.top)/t.k,img,t,side};
  }
  begin(e){
    const p=this.position(e);if(!p||e.button!==0)return;
    if(this.selecting&&(p.x<0||p.y<0||p.x>=p.img.w||p.y>=p.img.h))return;
    this.drag={id:e.pointerId,p,x:e.clientX,y:e.clientY,cx:this.cx,cy:this.cy};
    e.currentTarget.setPointerCapture(e.pointerId);
  }
  move(e){
    let p=this.position(e);if(!p)return;
    const d=this.drag;
    if(d&&d.id===e.pointerId){
      if(this.selecting){
        const rect={left:Math.floor(Math.max(0,Math.min(d.p.x,p.x))),top:Math.floor(Math.max(0,Math.min(d.p.y,p.y))),right:Math.ceil(Math.min(p.img.w,Math.max(d.p.x,p.x))),bottom:Math.ceil(Math.min(p.img.h,Math.max(d.p.y,p.y)))};
        if(rect.right>rect.left&&rect.bottom>rect.top)this.region={rect,side:p.side,label:"检视选区"};
      }else{this.cx=this.clamp(d.cx-(e.clientX-d.x)/p.t.k/p.img.w);this.cy=this.clamp(d.cy-(e.clientY-d.y)/p.t.k/p.img.h);}
      this.paint();p=this.position(e);
    }
    const x=Math.floor(p.x),y=Math.floor(p.y);if(x<0||y<0||x>=p.img.w||y>=p.img.h)return;
    const rgba=im=>Array.from(im.ctx.getImageData(x,y,1,1).data);
    const values=this.images.map(im=>(x<im.w&&y<im.h)?rgba(im):null);
    let msg=`(${x}, ${y})　`+this.images.map((im,i)=>im.label+" RGBA "+(values[i]?.join(",")||"—")).join("　");
    if(this.paired){const diff=values[1].map((v,i)=>v-values[0][i]);msg+="　ΔRGB "+diff.slice(0,3).join(",")+"　ΔA "+diff[3]+"　ΔLuma "+(diff[0]*.2126+diff[1]*.7152+diff[2]*.0722).toFixed(1);}
    this.querySelector(".pixel-read").textContent=msg;
  }
  end(e){if(this.drag?.id===e.pointerId){this.move(e);this.drag=null;}}
  locate(rect,label,other){
    if(!this.images?.length)return;
    this.region={rect,other,label,side:0};this.selecting=false;
    const {w,h}=this.images[0];this.cx=this.clamp((rect.left+rect.right)/2/w);this.cy=this.clamp((rect.top+rect.bottom)/2/h);
    this.zoom=Math.min(8,Math.max(1,Math.min(w/(rect.right-rect.left),h/(rect.bottom-rect.top))*.55));this.paint();
  }
  difference(){
    if(this.diff?.mode===this.mode)return this.diff.canvas;
    const [a,b]=this.images;
    const aa=a.ctx.getImageData(0,0,a.w,a.h),bb=b.ctx.getImageData(0,0,a.w,a.h);
    const canvas=document.createElement("canvas");canvas.width=a.w;canvas.height=a.h;
    const ctx=canvas.getContext("2d"),out=ctx.createImageData(a.w,a.h),gain=this.mode===3?4:1;
    for(let i=0;i<aa.data.length;i+=4){
      const alpha=Math.abs(bb.data[i+3]-aa.data[i+3]);
      for(let c=0;c<3;c++)out.data[i+c]=gain*Math.max(alpha,Math.abs(bb.data[i+c]-aa.data[i+c]));
      out.data[i+3]=255;
    }
    ctx.putImageData(out,0,0);this.diff={mode:this.mode,canvas};return canvas;
  }
  paint(){
    if(!this.ui)return;
    const n=this.images?.length||0;
    const combined=this.mode!==0&&n===2,shown=combined?1:Math.max(1,n);
    this.surfaces.style.setProperty("--views",shown);
    this.querySelector(".wipe-control").hidden=this.mode!==1||!combined;
    this.querySelector("[data-scale]").textContent=this.zoom.toFixed(1)+"×";
    this.querySelector("[data-box]").setAttribute("aria-pressed",String(!!this.selecting));
    this.querySelectorAll("[data-mode]").forEach(b=>{b.disabled=Number(b.dataset.mode)>0&&(!this.paired||n!==2);b.setAttribute("aria-pressed",String(Number(b.dataset.mode)===this.mode));});
    this.querySelector(".region-read").hidden=!this.region;
    if(this.region){
      const field=this.images[this.region.side]?.label==="固定参考图"?"target_region":"image_region";
      this.querySelector(".region-read code").textContent=JSON.stringify({[field]:this.region.rect});
      this.querySelector("[data-copy]").textContent="复制区域 JSON";
    }
    for(const [i,canvas] of this.canvases.entries()){
      canvas.parentElement.hidden=i>=shown;
      const im=this.images?.[i];
      if(!im){canvas.width=1;canvas.previousElementSibling.textContent="读取中";continue;}
      if(i>=shown)continue;
      const t=this.transform(canvas,im),dpr=Math.min(devicePixelRatio||1,2);
      if(!t.W||!t.H)continue;
      if(canvas.width!==Math.round(t.W*dpr))canvas.width=Math.round(t.W*dpr);
      if(canvas.height!==Math.round(t.H*dpr))canvas.height=Math.round(t.H*dpr);
      const ctx=canvas.getContext("2d");ctx.setTransform(dpr,0,0,dpr,0,0);ctx.clearRect(0,0,t.W,t.H);
      ctx.imageSmoothingEnabled=this.zoom<=2;
      const draw=image=>ctx.drawImage(image,t.left,t.top,im.w*t.k,im.h*t.k);
      if(combined&&this.mode===1){
        const cut=t.W*this.split;
        for(const [j,[left,right]] of [[0,cut],[cut,t.W]].entries()){ctx.save();ctx.beginPath();ctx.rect(left,0,right-left,t.H);ctx.clip();draw(this.images[j].canvas);ctx.restore();}
        ctx.fillStyle="#b6a0ff";ctx.fillRect(cut-1,0,2,t.H);
      }else draw(combined?this.difference():im.canvas);
      const label=combined?(this.mode===1?this.images.map(x=>x.label).join(" ｜ "):"逐像素绝对差 · 含 Alpha") : im.label;
      canvas.previousElementSibling.textContent=label+"　"+im.w+" × "+im.h;
      if(this.region&&(this.paired||this.region.side===i)){
        const r=i===1&&this.region.other?this.region.other:this.region.rect;
        ctx.strokeStyle="#ffb74b";ctx.lineWidth=2;ctx.strokeRect(t.left+r.left*t.k,t.top+r.top*t.k,(r.right-r.left)*t.k,(r.bottom-r.top)*t.k);
      }
    }
  }
}
customElements.define("shader-inspector",ShaderInspector);

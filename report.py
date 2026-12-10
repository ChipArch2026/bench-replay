"""Portable report for a completed transient replay."""
from html import escape
import json

PAGE = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>芯构台架实测回放</title>
<style>
:root{background:#eff5f2;color:#10251d;font:16px Inter,"Microsoft YaHei",sans-serif}
main{max-width:1050px;margin:0 auto;padding:36px 20px 54px}
h1{font-size:clamp(26px,6vw,42px);margin:.3em 0} h2{font-size:1.15rem;margin-top:1.8rem}p{line-height:1.55}
.card{background:white;border:1px solid #abccc0;border-radius:12px;padding:16px}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:10px 7px;border-bottom:1px solid #d9e9e3}
canvas{width:100%;display:block} output{display:block;min-height:1.5em;font-size:.9rem;margin-top:12px}
small{color:#344a41} .ref{color:#0a6249}.sim{color:#233daf}.load{color:#925119}
</style>
<main><h1>负载瞬态回放</h1><p>{{title}} · {{origin}} · {{count}} 个采样点</p>
<div class="card">
<p><b class="load">负载电流</b>　<b class="ref">输入记录 VOUT</b>　<b class="sim">Spectre VOUT</b></p>
<canvas id="plot" height="414" aria-label="负载电流和输出电压随时间的变化图"></canvas><output id="cursor">移动指针查看采样值</output></div>
<h2>同一次负载激励下的测量</h2><div class="card">
<table><thead><tr><th scope="col">指标</th><th scope="col">输入记录</th><th scope="col">Spectre</th></tr></thead>
<tbody>{{rows}}</tbody></table>
<p>峰值电压差 {{peak}} mV · 电压差 RMS {{rms}} mV</p>
<small>时间以电流首次上穿 {{trigger}} mA 为零点。回落后按 ±{{band}} mV、持续 {{dwell}} µs 计算恢复时间。</small>
</div></main>
<script id="data" type="application/json">{{data}}</script><script>
const points=JSON.parse(document.getElementById("data").textContent);
const canvas=document.getElementById("plot"), cursor=document.getElementById("cursor"), ctx=canvas.getContext("2d");
const left=60,right=15,chartTop=20,end=390,height=414;
function draw(selection){
 const width=canvas.clientWidth, ratio=window.devicePixelRatio||1;
 canvas.width=width*ratio; canvas.height=height*ratio; canvas.style.height=height+"px";
 ctx.scale(ratio,ratio);
 const min=points[0][0],max=points[points.length-1][0];
 const x=t=>left+(t-min)/(max-min)*Math.max(1,width-left-right);
 ctx.font="12px Inter, sans-serif";
 function panel(y,h,columns,colors,unit){
   let low=Infinity,high=-Infinity;
   for(const row of points)for(const col of columns){low=Math.min(low,row[col]);high=Math.max(high,row[col])}
   const pad=Math.max((high-low)*.07,unit==="V"?0.0001:0.001); low-=pad;high+=pad;
   const scale=v=>y+h-(v-low)/(high-low)*h;
   ctx.strokeStyle="#dce9e3";ctx.fillStyle="#3b5149";
   for(let i=0;i<=3;i++){
    const value=low+(high-low)*i/3, yy=scale(value);
    ctx.beginPath();ctx.moveTo(left,yy);ctx.lineTo(width-right,yy);ctx.stroke();
    ctx.fillText(value.toFixed(unit==="V"?4:1),4,yy+3);
   }
   ctx.fillText(unit,4,y-6);
   columns.forEach((col,idx)=>{
     ctx.strokeStyle=colors[idx];ctx.lineWidth=1.65;ctx.setLineDash(idx?[5,3]:[]);
     ctx.beginPath();
     points.forEach((row,k)=>k?ctx.lineTo(x(row[0]),scale(row[col])):ctx.moveTo(x(row[0]),scale(row[col])));
     ctx.stroke();
   });ctx.setLineDash([]);ctx.lineWidth=1;
 }
 panel(chartTop,118,[1],["#925119"],"mA");
 panel(178,182,[2,3],["#0a6249","#233daf"],"V");
 ctx.fillStyle="#3b5149";
 for(let i=0;i<=5;i++){const t=min+(max-min)*i/5;ctx.fillText(t.toFixed(1),x(t)-10,377);}
 ctx.fillText("相对触发时间（µs）",left,407);
 if(selection){
    ctx.strokeStyle="#55685e";
    ctx.beginPath();ctx.moveTo(x(selection[0]),chartTop);ctx.lineTo(x(selection[0]),end);ctx.stroke();
 }
}
canvas.addEventListener("pointermove",event=>{
 const fraction=Math.max(0,Math.min(1,(event.offsetX-left)/(canvas.clientWidth-left-right)));
 const target=points[0][0]+fraction*(points.at(-1)[0]-points[0][0]);let lo=0,hi=points.length-1;
 while(hi-lo>1){const mid=Math.floor((lo+hi)/2);if(points[mid][0]<target)lo=mid;else hi=mid;}
 const row=Math.abs(points[lo][0]-target)<Math.abs(points[hi][0]-target)?points[lo]:points[hi];
 cursor.textContent=row[0].toFixed(2)+" µs · "+row[1].toFixed(2)+" mA · "+row[2].toFixed(4)+" V · "+row[3].toFixed(4)+" V";
 draw(row);
});
window.addEventListener("resize",()=>draw());draw();
</script></html>"""


def format_value(value, scale):
    return "观测窗内未恢复" if value is None else f"{value*scale:.4f}"


def report(path, summary, comparison):
    labels = (("负载跌落（mV）","droop_v",1000),("卸载过冲（mV）","unload_overshoot_v",1000),
              ("卸载恢复时间（µs）","recovered_s",1e6))
    provenance = {"synthetic":"软件生成样例", "scope_csv":"示波器 CSV", "scpi":"SCPI 采集",
                  "instrument_emulator":"SCPI 软件模拟器"}
    rows = "".join("<tr><th scope=row>"+label+"</th>"+ "".join(
        "<td>"+format_value(summary[source][key],scale)+"</td>" for source in ("reference","spectre"))+"</tr>"
        for label,key,scale in labels)
    points = [[t*1e6,i*1000,ref,sim] for t,i,ref,sim,_ in comparison]
    fields = {"title":escape(summary["test"]),"origin":provenance[summary["origin"]],
              "count":str(summary["samples"]),"rows":rows,"data":json.dumps(points,separators=(",",":")),
              "peak":format_value(summary["peak_abs_error_v"],1000),"rms":format_value(summary["rms_error_v"],1000),
              "trigger":format_value(summary["threshold_a"],1000),"band":format_value(summary["recovery_band_v"],1000),
              "dwell":format_value(summary["dwell_s"],1e6)}
    import re
    path.write_text(re.sub(r"\{\{(\w+)\}\}",lambda m:fields[m[1]],PAGE),encoding="utf-8")


TRANSIENT_PAGE = """<!doctype html>
<html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>芯构瞬态测试</title>
<style>
:root{font:16px Inter,"Microsoft YaHei",sans-serif;color:#152c26;background:#eff5f2}
main{max-width:1050px;margin:auto;padding:28px 18px 48px}
h1{font-size:clamp(24px,4vw,42px);margin:.25em 0}h2{font-size:1.2rem}
section{background:white;border:1px solid #abccc0;border-radius:12px;padding:16px;margin-top:16px}
.meta,label,output{color:#3b5149}.ref{color:#12654e}.sim{color:#253c9d}
select{font:inherit;padding:5px;margin:0 8px}canvas{width:100%;height:340px;display:block}
output{display:block;min-height:1.5em;font-variant-numeric:tabular-nums}
.scroll{overflow-x:auto}table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
td,th{text-align:left;padding:7px;border-bottom:1px solid #d9e9e3}
</style>
<main>
<h1>{{title}}</h1><p class="meta">{{provenance}} · {{samples}} 个采样点</p>
<section aria-label="波形">
<label for="channel">通道</label><select id="channel">{{options}}</select>
<b class="ref">记录</b> {{legend}}
<canvas id="plot" aria-label="记录波形及可用的 Spectre 波形"></canvas>
<output id="sample" aria-live="off">移动指针查看样点</output>
</section>
{{tables}}
</main>
<script type="application/json" id="data">{{data}}</script>
<script>
const data = JSON.parse(document.getElementById("data").textContent);
const canvas = document.getElementById("plot");
const selector = document.getElementById("channel");
const result = document.getElementById("sample");
const pen = canvas.getContext("2d");
const left = 90, right = 18, chartTop = 21, height = 278;
const first = data.time[0], last = data.time[data.time.length - 1];
const fmt = value => Number(value).toPrecision(6);
let cursor = -1;
function plot() {
  const {reference, spectre, unit, time: nativeTime} = data.channels[selector.value];
  const times = nativeTime || data.time;
  const width = canvas.clientWidth;
  const ratio = window.devicePixelRatio || 1;
  canvas.width = width * ratio;
  canvas.height = 340 * ratio;
  pen.scale(ratio, ratio);
  const span = Math.max(1, width - right - left);
  const timeX = time => left + span * (time - first) / (last - first);
  let low = Infinity, high = -Infinity;
  for (const trace of [reference, spectre].filter(Boolean)) {
    for (const value of trace) { low = Math.min(low, value); high = Math.max(high, value); }
  }
  const padding = (high - low || Math.max(Math.abs(high), 1) * .1) * .08;
  low -= padding;
  high += padding;
  const ordinate = value => chartTop + height * (high - value) / (high - low);
  pen.font = "12px Inter, sans-serif";
  pen.fillStyle = "#3b5149";
  pen.fillText(unit, 8, 14);
  for (let i = 0; i <= 4; i++) {
    const value = low + (high - low) * i / 4;
    const y = ordinate(value);
    pen.strokeStyle = "#d8e6df";
    pen.beginPath(); pen.moveTo(left, y); pen.lineTo(width - right, y); pen.stroke();
    pen.fillText(fmt(value), 8, y + 4);
  }
  for (const marker of Object.values(data.markers)) {
    const x = timeX(marker);
    pen.strokeStyle = "#b2c6bd";
    pen.beginPath(); pen.moveTo(x, chartTop); pen.lineTo(x, chartTop + height); pen.stroke();
  }
  function traceLine(trace, color, dash) {
    pen.strokeStyle = color;
    pen.lineWidth = 1.5;
    pen.setLineDash(dash);
    pen.beginPath();
    trace.forEach((value, i) => {
      const x = timeX(times[i]), y = ordinate(value);
      if (i) pen.lineTo(x, y); else pen.moveTo(x, y);
    });
    pen.stroke();
    pen.setLineDash([]);
  }
  if (reference) traceLine(reference, "#12654e", []);
  if (spectre) traceLine(spectre, "#253c9d", [6, 3]);
  pen.fillText(fmt(first), left, 319);
  pen.textAlign = "right";
  pen.fillText(fmt(last), width - right, 319);
  pen.textAlign = "center";
  pen.fillText("相对时间（s）", left + span / 2, 335);
  if (cursor >= 0) {
    const x = timeX(times[cursor]);
    pen.strokeStyle = "#40514b";
    pen.beginPath(); pen.moveTo(x, chartTop); pen.lineTo(x, chartTop + height); pen.stroke();
    result.textContent = fmt(times[cursor]) + " s"
      + (reference ? " · 记录 " + fmt(reference[cursor]) + " " + unit : "")
      + (spectre ? " · Spectre " + fmt(spectre[cursor]) + " " + unit : "");
  }
}
canvas.addEventListener("pointermove", event => {
  const times = data.channels[selector.value].time || data.time;
  const fraction = Math.max(0, Math.min(1, (event.offsetX - left) / (canvas.clientWidth - left - right)));
  const time = first + fraction * (last - first);
  let lo = 0, hi = times.length - 1;
  while (hi - lo > 1) {
    const middle = (hi + lo) >>> 1;
    if (times[middle] < time) lo = middle; else hi = middle;
  }
  cursor = time - times[lo] <= times[hi] - time ? lo : hi;
  plot();
});
selector.addEventListener("change", () => {
  cursor = -1;
  result.textContent = "移动指针查看样点";
  plot();
});
window.addEventListener("resize", plot);
plot();
</script></html>"""


def transient_report(path, summary, times, reference, simulation, native=None):
    def formatted(value):
        return "—" if value is None else f"{value:.6g}"

    def table(title, columns, rows):
        if not rows:
            return ""
        header = "".join(f"<th scope=col>{escape(column)}</th>" for column in columns)
        body = "".join("<tr>" + "".join(f"<td>{escape(str(value))}</td>" for value in row) + "</tr>"
                       for row in rows)
        return (f"<section><h2>{title}</h2><div class=scroll><table><thead><tr>{header}</tr></thead>"
                f"<tbody>{body}</tbody></table></div></section>")

    def measurement_cell(spec, source):
        states = {"pass": "通过", "fail": "超限", "missing": "未测得", "unrated": ""}
        status = states.get(spec.get(source + "_status"), "")
        return " · ".join(part for part in (formatted(spec.get(source)), status) if part)

    channels, options = {}, []
    native = native or {}
    order = [*simulation, *native, *(name for name in reference if name not in simulation)]
    for name in order:
        unit = summary["units"].get(name, "")
        channels[name] = {"reference": reference.get(name), "spectre": simulation.get(name), "unit": unit}
        if name in native:
            channels[name]["time"], channels[name]["spectre"] = native[name]
        options.append(f'<option value="{escape(name)}">{escape(name)}</option>')
    measured_rows = [
        (name, spec["signal"], spec["unit"], measurement_cell(spec, "reference"),
         measurement_cell(spec, "spectre")) for name, spec in summary["measurements"].items()
    ]
    marker_rows = [(name, formatted(value)) for name, value in summary["markers_s"].items()]
    error_rows = [(name, spec["unit"], formatted(spec["peak_abs"]), formatted(spec["rms"]))
                  for name, spec in summary["differences"].items()]
    provenance = {"synthetic": "软件生成样例", "scope_csv": "示波器 CSV",
                  "scpi": "SCPI 采集", "instrument_emulator": "SCPI 软件模拟器",
                  "supply_scpi": "电源测量数据", "supply_emulator": "电源协议模拟器",
                  "device_scpi": "仪器测量数据", "device_emulator": "仪器协议模拟器",
                  "generator_settings": "按信号发生器设定重建", "generator_emulator": "软件模拟器的信号发生器设定"}
    data = {"time": times, "channels": channels, "markers": summary["markers_s"]}
    fields = {
        "title": escape(summary["test"]), "provenance": escape(provenance.get(summary["origin"], summary["origin"])),
        "samples": str(summary["samples"]), "options": "".join(options),
        "legend": '<b class="sim">Spectre</b>' if simulation or native else "",
        "tables": table("测量结果", ("指标", "通道", "单位", "记录", "Spectre"), measured_rows)
        + table("波形差异", ("通道", "单位", "最大绝对差", "RMS 差"), error_rows)
        + table("时间标记", ("事件", "相对时间（s）"), marker_rows),
        "data": json.dumps(data, separators=(",", ":"), allow_nan=False).replace("<", "\\u003c"),
    }
    import re
    path.write_text(re.sub(r"\{\{(\w+)\}\}", lambda match: fields[match[1]], TRANSIENT_PAGE), encoding="utf-8")

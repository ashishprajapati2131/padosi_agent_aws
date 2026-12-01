/* MdrtReportKit: builds the 70-page "Mission 2027 Report" PDF in any language.
 * Needs globals window.jspdf.jsPDF (jsPDF 2.5.1) and window.qrcode (qrcode-generator 1.4.4).
 * window.MdrtReportKit.build(input) -> Promise<Blob>, .collect(input) -> string[] (translatable templates). */
(function () {
'use strict';

/* ---------- data (from the approved Mission 2027 page) ---------- */
const clubs=[
{n:'BM Club',fyc:37000,life:[50,150]},{n:'Distinguished Club',fyc:50000,life:[40,null]},{n:'DM Club',fyc:63000,life:[80,250]},{n:'ZM Club',fyc:147000,life:[100,400]},{n:"Chairman’s Club",fyc:210000,life:[130,600]},
{n:'Galaxy Club',fyp:4000000,fyc:1000000,or:1},{n:'MDRT',fyp:5210000,fyc:1302500,or:1},{n:'Corporate Club',fyc:1800000},{n:'Elite E',fyc:3500000},{n:'COT',fyp:15630000,fyc:3907500,or:1},{n:'Elite E1',fyc:5000000},{n:'Elite E2',fyc:7500000},{n:'TOT',fyp:31260000,fyc:7915000,or:1},{n:'Elite E3',fyc:10000000}];
clubs.forEach((c,i)=>c.r=i+1);
const none={n:'No club yet',fyc:0,r:0};
const GAPS=[
['Digitalization','globe',k=>'Prospects check you online before they meet you.','Set up your website and digital card.'],
['Digital Marketing','mega',k=>`Your peak month needs ${num(k.pk*20)} prospects.`,'Run local campaigns 3 weeks before each peak.'],
['Social Media Branding','share',k=>'Being seen daily builds trust before the first call.','Post 5 times a week; share customer stories with consent.'],
['Google 1st Page Listing','search',k=>'People search for an agent near them before they call.','Complete your Google Business Profile and collect reviews.'],
['Easy AI Tools','ai',k=>'Save hours on posts, messages and follow-ups.','Use AI for daily posts and follow-up messages.'],
['Regular Training','cap',k=>'Better pitches lift your closure ratio above 25%.','Block one hour a week for training.'],
['Daily Business Tools','bag',k=>`${num(k.dPk)} contacts a peak day needs a system, not memory.`,'Log every lead and follow-up the same day.'],
['Daily New Prospects','user',k=>`You need ${num(k.n*20)} prospects across 2027.`,'Keep 100 fresh names on your list at all times.'],
['Customer Impressing Tools','star',k=>'A clear presentation shortens the decision.','Use clean illustrations and benefit summaries.'],
['Make Existing Customer your Marketer','users',k=>`${num(k.n)} customers x 2 referrals = ${num(k.n*2)} warm leads.`,'Ask for 2 referrals at every policy delivery.'],
['After Sales Service Support','head',k=>'Happy customers renew, refer and buy again.','Wish birthdays, remind premiums, help with claims.']];
const fmt=n=>'₹'+Math.round(n).toLocaleString('en-IN');
const sh=n=>n>=1e7?'₹'+(n/1e7).toFixed(2)+' Cr':n>=1e5?'₹'+(n/1e5).toFixed(1)+' L':fmt(n);
const num=n=>Math.round(n).toLocaleString('en-IN');
const MON=['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
const FULL=['January','February','March','April','May','June','July','August','September','October','November','December'];
/* season weights: peaks Jan-Mar (tax season) and Nov-Dec */
const SW=[.12,.13,.17,.04,.05,.05,.05,.06,.06,.07,.09,.11];
const PEAK=i=>i<3||i>9;
const SEAS=[{k:'Peak season 1',m:'Jan – Mar',ix:[0,1,2],pk:1,f:['Tax-saving season: the financial year ends on 31 March.','Daily calling block, no exceptions.','Build a list of 100 names in week 1.']},{k:'Regular months',m:'Apr – Oct',ix:[3,4,5,6,7,8,9],pk:0,f:['Referrals from your peak-season customers.','After-sales service builds next peak’s pipeline.','Training and digital branding.']},{k:'Peak season 2',m:'Nov – Dec',ix:[10,11],pk:1,f:['Festive-season family-protection conversations.','Close every pending proposal.','Year-end push to qualify.']}];
const T0=Date.parse('2027-01-01T00:00:00+05:30');
const daysLeft=()=>Math.max(0,Math.ceil((T0-Date.now())/864e5));
const goal=c=>c.fyp||c.fyc/.25;
let S=null; // visitor state for the render in progress (render is synchronous)
const need=()=>S.tgt&&S.avg>0?Math.ceil(goal(S.tgt)/S.avg):0;
function alloc(n){const raw=SW.map(w=>n*w),fl=raw.map(Math.floor);let r=n-fl.reduce((a,b)=>a+b,0);raw.map((x,i)=>[x-fl[i],i]).sort((a,b)=>b[0]-a[0]).forEach(([_,i])=>{if(r>0){fl[i]++;r--}});return fl}
function K(){const n=need(),v=alloc(n),cum=[];v.reduce((a,b,i)=>(cum[i]=a+b),0);const pk=Math.max(...v),regs=v.slice(3,10),reg=Math.max(1,Math.ceil(regs.reduce((a,b)=>a+b,0)/7));const sv=SEAS.map(s=>s.ix.reduce((a,i)=>a+v[i],0));return{n,v,cum,pk:Math.max(1,pk),reg,sv,dPk:Math.ceil(Math.max(1,pk)*20/22),dReg:Math.ceil(reg*20/22)}}
const lateCost=k=>Math.round((1/SW.slice(k).reduce((a,b)=>a+b,0)-1)*100);
function ladderSteps(){const a=S.cur.r,b=S.tgt.r;let s=[];for(let r=Math.max(a,1);r<=b;r++)s.push(clubs[r-1]);if(a===0)s.unshift(none);if(s.length>6)s=[s[0],{n:'…'},...s.slice(-4)];return s}
const short=n=>n.replace(' Club','').replace('Chairman’s','Chairman').replace('Distinguished','Disting.').replace('No club yet','Start');
const clean=t=>String(t).replace(/[’‘]/g,"'").replace(/→/g,'>').replace(/[–—]/g,'-').replace(/₹/g,'Rs. ').replace(/…/g,'...');
const first=s=>String(s).split(/\s+/)[0];

/* ---------- translation: T(s) -> template lookup ---------- */
const FONT={gu:'Noto Sans Gujarati',hi:'Noto Sans Devanagari',mr:'Noto Sans Devanagari',ne:'Noto Sans Devanagari',sa:'Noto Sans Devanagari',kok:'Noto Sans Devanagari',mai:'Noto Sans Devanagari',doi:'Noto Sans Devanagari',brx:'Noto Sans Devanagari',bn:'Noto Sans Bengali',as:'Noto Sans Bengali',mni:'Noto Sans Bengali',ta:'Noto Sans Tamil',te:'Noto Sans Telugu',kn:'Noto Sans Kannada',ml:'Noto Sans Malayalam',pa:'Noto Sans Gurmukhi',or:'Noto Sans Oriya',ur:'Noto Naskh Arabic',ks:'Noto Naskh Arabic',sd:'Noto Naskh Arabic',sat:'Noto Sans Ol Chiki'};
const rx=s=>s.replace(/[.*+?^${}()|[\]\\]/g,'\\$&');
const B='(?<![\\p{L}\\p{N}])',E='(?![\\p{L}\\p{N}])';
// club and gap names inside longer sentences become tokens (translated separately) so templates stay stable across visitors
const PHR=[...clubs.map(c=>c.n),none.n,...GAPS.map(g=>g[0])].map(clean).sort((a,b)=>b.length-a.length),PSET=new Set(PHR);
const hasWords=t=>/\p{L}/u.test(t.replace(/\{\d+\}/g,''));

/* en && !rec: identity. rec: Set that records templates. dict: {template: translation}. */
function makeT(I,dict,rec,en){
 const vis=[[I.email,3],[I.mobile,3],[I.name,3],[first(I.name||''),3],[I.branch,2]].map(([x,m])=>[clean(String(x||'').trim()),m]).filter(([x,m])=>x.length>=m).map(([x])=>x);
 const alts=['https?://[^\\s]+','[^\\s@]+@[^\\s@]+\\.[^\\s@]+',...[...new Set(vis)].sort((a,b)=>b.length-a.length).map(x=>B+rx(x)+E),
  B+'(?:'+PHR.map(rx).join('|')+')'+E,'Rs\\. ?\\d(?:[\\d,]*\\d)?(?:\\.\\d+)?(?: (?:L|Cr)(?!\\p{L}))?','\\d(?:[\\d,]*\\d)?(?:\\.\\d+)?%?'];
 const re=new RegExp(alts.join('|'),'gu');
 const T=s=>{s=String(s);if(!s.trim()||(en&&!rec))return s;
  const v=[];const t=PSET.has(s)?s:s.replace(re,m=>'{'+(v.push(PSET.has(m)?T(m):m)-1)+'}');
  if(rec&&hasWords(t))rec.add(t);
  const o=(!en&&dict&&typeof dict[t]==='string'&&dict[t].trim())?dict[t]:t;
  return o.replace(/\{(\d+)\}/g,(m,i)=>v[i]!=null?v[i]:m)};
 return T;
}

/* ---------- jsPDF text hooks: translate, and (non-English) draw text as canvas images ---------- */
function hookDoc(d,T,family){
 const o={text:d.text,split:d.splitTextToSize,gtw:d.getTextWidth,sf:d.setFont,sfs:d.setFontSize,stc:d.setTextColor};
 const st={style:'normal',size:d.getFontSize(),color:'rgb(0,0,0)'};
 d.setFont=function(n,s){st.style=s||'normal';return o.sf.apply(d,arguments)};
 d.setFontSize=function(z){st.size=z;return o.sfs.apply(d,arguments)};
 d.setTextColor=function(r,g,b){st.color=typeof r==='string'?r:g===undefined?`rgb(${r},${r},${r})`:`rgb(${r},${g},${b})`;return o.stc.apply(d,arguments)};
 let wmm,split;
 if(!family){wmm=s=>o.gtw.call(d,s);split=(s,w)=>o.split.call(d,s,w)}
 else{
  const cv=document.createElement('canvas'),cx=cv.getContext('2d'),SC=4,MM=0.352778/SC; // 4px per pt
  const setF=()=>{cx.font=`${/italic/.test(st.style)?'italic ':''}${/bold/.test(st.style)?'bold ':''}${st.size*SC}px "${family}", "Noto Sans", sans-serif`};
  wmm=s=>{setF();return cx.measureText(s).width*MM};
  split=(s,w)=>String(s).split('\n').flatMap(p=>{const out=[];let cur='';p.split(/ +/).forEach(word=>{const t=cur?cur+' '+word:word;if(cur&&wmm(t)>w){out.push(cur);cur=word}else cur=t});out.push(cur);return out});
  const cache=new Map();let nImg=0;
  const img=s=>{const key=st.style+'|'+st.size+'|'+st.color+'|'+s;let r=cache.get(key);if(r)return r;
   setF();const m=cx.measureText(s),pad=2,l=Math.ceil(Math.max(0,m.actualBoundingBoxLeft||0)),asc=Math.ceil(Math.max(m.actualBoundingBoxAscent||0,st.size*SC*.8)),dsc=Math.ceil(Math.max(m.actualBoundingBoxDescent||0,st.size*SC*.25));
   const W=Math.max(1,Math.ceil(l+Math.max(m.width,m.actualBoundingBoxRight||0))+2*pad),H=asc+dsc+2*pad;
   cv.width=W;cv.height=H;setF();cx.fillStyle=st.color;cx.textBaseline='alphabetic';cx.fillText(s,pad+l,pad+asc);
   r={data:cv.toDataURL('image/png'),w:W*MM,h:H*MM,ox:(pad+l)*MM,oy:(pad+asc)*MM,adv:m.width*MM,alias:'mdrt_t'+(++nImg)};cache.set(key,r);return r};
  o.draw=(s,x,y,al)=>{if(!s.trim())return;const r=img(s),x0=al==='right'?x-r.adv:al==='center'?x-r.adv/2:x;
   d.addImage(r.data,'PNG',x0-r.ox,y-r.oy,r.w,r.h,r.alias,'FAST')};
 }
 d.splitTextToSize=(s,w)=>split(T(s),w);
 d.getTextWidth=s=>wmm(T(s));
 // arrays come from our splitTextToSize, so they are already translated
 d.text=function(s,x,y,op){op=Object.assign({},op);let L=Array.isArray(s)?s:[T(s)];
  if(!Array.isArray(s)&&op.maxWidth)L=split(L[0],op.maxWidth);delete op.maxWidth;
  if(!family){o.text.call(d,L.length>1||Array.isArray(s)?L:L[0],x,y,op);return d}
  const lh=st.size*d.getLineHeightFactor()*0.352778;L.forEach((ln,i)=>o.draw(String(ln),x,y+i*lh,op.align));return d};
 return d;
}

/* ---------- PDF helpers (unchanged design) ---------- */
function pdfKit(d){
 const C={ink:[15,27,51],mut:[100,112,137],line:[226,231,238],navy:[11,63,135],nbg:[235,241,250],green:[17,96,59],gbg:[232,243,236],soft:[244,246,249],gold:[244,169,29],goldbg:[255,246,226],gink:[122,82,8],red:[201,67,47],w:[255,255,255]};
 const fill=c=>d.setFillColor(...c),col=c=>d.setTextColor(...c),draw=c=>d.setDrawColor(...c),font=(w,z)=>{d.setFont('helvetica',w);d.setFontSize(z)};
 const tx=(s,x,y,o)=>d.text(clean(s),x,y,o);
 const para=(s,x,y,w,z=10,c=C.ink,wt='normal')=>{font(wt,z);col(c);const Ls=d.splitTextToSize(clean(s),w);d.text(Ls,x,y);return y+Ls.length*z*.47};
 const box=(x,y,w,h,bg,r=2.5)=>{fill(bg);d.roundedRect(x,y,w,h,r,r,'F')};
 const kpi=(x,y,w,l,v,c=C.ink,bg)=>{if(bg)box(x,y,w,19,bg,2);else{draw(C.line);d.setLineWidth(.3);d.roundedRect(x,y,w,19,2,2,'S')}col(C.mut);font('normal',8);tx(l,x+4,y+6.5);col(c);font('bold',14);tx(v,x+4,y+14.5)};
 const h2=(s,y,x=14)=>{col(C.ink);font('bold',12.5);tx(s,x,y);return y+7};
 const bullets=(Ls,x,y,w,z=9.5,c=C.green)=>{Ls.forEach(s=>{fill(c);d.circle(x+1,y-1.2,.8,'F');y=para(s,x+4,y,w-4,z)+1.6});return y};
 const head=(x,y,cols,ws,al)=>{let cx=x;box(x,y,ws.reduce((s,v)=>s+v,0),8,C.nbg,1.5);font('bold',8.5);col(C.navy);cols.forEach((c,i)=>{tx(c,al&&al[i]==='r'?cx+ws[i]-3:cx+3,y+5.4,al&&al[i]==='r'?{align:'right'}:{});cx+=ws[i]});return y+8};
 const table=(x,y,cols,rows,ws,al,z=9,rh=8)=>{y=head(x,y,cols,ws,al);const W=ws.reduce((s,v)=>s+v,0);
  rows.forEach(r=>{let cx=x;if(r.hl){box(x,y,W,rh,C.gbg,0)}font(r.b?'bold':'normal',z);r.forEach((c,i)=>{col(i===0&&r.hl?C.green:C.ink);tx(String(c),al[i]==='r'?cx+ws[i]-3:cx+3,y+rh*.68,al[i]==='r'?{align:'right'}:{});cx+=ws[i]});draw(C.line);d.setLineWidth(.2);d.line(x,y+rh,x+W,y+rh);y+=rh});return y};
 const grid=(x,y,cols,ws,rows,rh,no0)=>{const y0=y;y=head(x,y,cols,ws);const W=ws.reduce((s,v)=>s+v,0);draw(C.line);d.setLineWidth(.2);
  for(let r=0;r<rows;r++){if(no0!=null){col(C.mut);font('normal',8.5);tx(String(no0+r),x+3,y+rh*.65)}d.line(x,y+rh,x+W,y+rh);y+=rh}
  let cx=x;ws.slice(0,-1).forEach(w=>{cx+=w;d.line(cx,y0+8,cx,y)});return y};
 const lines=(x,y,w,k,g=8)=>{draw(C.line);d.setLineWidth(.25);for(let i=0;i<k;i++)d.line(x,y+i*g,x+w,y+i*g);return y+(k-1)*g};
 const logo=(x,y,h)=>{if(S.logo)d.addImage(S.logo,'JPEG',x,y,h*3.77,h,'mdrt_logo')};
 const pin=(x,y,h)=>{if(S.pin)d.addImage(S.pin,'JPEG',x,y,h*.833,h,'mdrt_pin')};
 const qr=(u,x,y,s)=>{if(!u||!window.qrcode)return;const q=window.qrcode(0,'M');q.addData(u);q.make();const n=q.getModuleCount(),c=s/n;fill([0,0,0]);
  for(let r=0;r<n;r++)for(let k=0;k<n;){if(!q.isDark(r,k)){k++;continue}let e=k;while(e<n&&q.isDark(r,e))e++;d.rect(x+k*c,y+r*c,(e-k)*c+.02,c+.02,'F');k=e}};
 return{d,C,fill,col,draw,font,tx,para,box,kpi,h2,bullets,head,table,grid,lines,logo,pin,qr}}

/* monthly bar chart with peak shading */
function pdfChart(P,k,x0,top,cw,ch){const{d,C,fill,col,draw,font,tx}=P,v=k.v,mx=Math.max(...v,1),base=top+ch,st=cw/12,bw=st*.58;
 [[0,3],[10,12]].forEach(([a,b])=>{fill(C.gbg);d.roundedRect(x0+st*a,top-7,st*(b-a),ch+7,1.5,1.5,'F');col(C.green);font('bold',7);tx('PEAK',x0+st*(a+b)/2,top-2.5,{align:'center'})});
 draw(C.line);d.setLineWidth(.2);[0,.5,1].forEach(f=>{const y=base-ch*f;d.line(x0,y,x0+cw,y);col(C.mut);font('normal',7);tx(num(mx*f),x0-2,y+1,{align:'right'});tx(f*100+'%',x0+cw+2,y+1)});
 const pts=[];v.forEach((x,i)=>{const cx=x0+st*i+st/2,h=ch*x/mx;fill(PEAK(i)?C.green:C.navy);if(h>0)d.roundedRect(cx-bw/2,base-h,bw,h,1,1,'F');col(C.ink);font('bold',7);tx(num(x),cx,base-h-1.5,{align:'center'});col(C.mut);font('normal',8);tx(MON[i],cx,base+5,{align:'center'});pts.push([cx,base-ch*k.cum[i]/Math.max(1,k.n)])});
 draw(C.ink);d.setLineWidth(.6);for(let i=1;i<12;i++)d.line(...pts[i-1],...pts[i]);
 const pm=Math.round(k.cum[2]/Math.max(1,k.n)*100);[[2,pm+'% by Mar'],[11,'100%']].forEach(([i,l])=>{fill(C.w);d.circle(pts[i][0],pts[i][1],1.2,'FD');col(C.ink);font('bold',8);i===11?tx(l,pts[i][0]-2.5,pts[i][1]+4.5,{align:'right'}):tx(l,pts[i][0]+2.5,pts[i][1]-2.5)})}

/* club ladder */
function pdfLadder(P,x,y,w,h,dark){const{d,C,fill,col,font,tx}=P,s=ladderSteps(),L=s.length,gap=2.5,bw=(w-gap*(L-1))/L;
 s.forEach((c,i)=>{const hh=h*(.3+.7*i/Math.max(1,L-1)),bx=x+i*(bw+gap),by=y+h-hh,goalS=i===L-1,now=i===0;
  fill(goalS?[255,211,107]:dark?(now?[120,150,190]:[60,95,150]):(now?[190,205,225]:C.nbg));d.roundedRect(bx,by,bw,hh,1.5,1.5,'F');
  col(goalS?[58,38,0]:dark?C.w:C.navy);font('bold',7);tx(clean(short(c.n)),bx+bw/2,y+h-2.5,{align:'center',maxWidth:bw-1});
  if(now||goalS){col(goalS?[255,211,107]:dark?C.w:C.navy);font('bold',7.5);tx(now?'YOU':'2027',bx+bw/2,by-2,{align:'center'})}})}

/* ---------- input -> state ---------- */
function state(I){
 const byName=n=>{const c=clean(String(n||'').trim());return c===clean(none.n)?none:clubs.find(x=>clean(x.n)===c)};
 const cur=byName(I.cur),tgt=byName(I.tgt);
 if(!cur)throw new Error('Unknown current club: '+I.cur);
 if(!tgt||tgt===none)throw new Error('Unknown target club: '+I.tgt);
 const gn=(I.gaps||[]).map(g=>clean(g).trim());
 const plans=(I.plans||[]).slice(0,5);if(!plans.length)throw new Error('At least one plan is required');
 return{cur,tgt,intl:I.intl||'',avg:Math.max(0,+I.avg||0),gaps:GAPS.map((g,i)=>gn.includes(clean(g[0]))?i:-1).filter(i=>i>=0),
  agent:{name:String(I.name||'').trim(),branch:String(I.branch||'').trim(),email:String(I.email||'').trim(),mobile:String(I.mobile||'').trim()},
  plans,regUrl:String(I.regUrl||''),salesQrUrl:String(I.salesQrUrl||''),stall:String(I.stall||'').trim(),logo:I.logo||null,pin:I.pin||null};
}

/* ---------- full report (page-for-page as the approved makeKit) ---------- */
function render(d){const P=pdfKit(d),{C,fill,col,draw,font,tx,para,box,kpi,h2,bullets,table,grid,lines}=P,t=S.tgt,k=K(),n=k.n,v=k.v,a=S.agent,nm=a.name||'Agent',br=a.branch||'',f1=first(nm);
 const title=t.n==='Corporate Club'?'Corporate Club + MDRT':t.n+(S.intl?' + '+S.intl:'');
 const days=daysLeft(),dt=new Date().toLocaleDateString('en-IN',{day:'numeric',month:'long',year:'numeric'});
 const toc=[];let pg=0;
 const page=(sec,ttl,inToc)=>{if(pg)d.addPage();pg++;if(inToc)toc.push([inToc,pg]);if(pg===1)return;
  P.pin(14,7,8);col(C.navy);font('bold',8.5);tx('Mission 2027 Report',23,12.5);col(C.mut);font('normal',8.5);tx(nm+(br?'  |  Branch '+br:''),196,12.5,{align:'right'});draw(C.line);d.setLineWidth(.3);d.line(14,17,196,17);
  if(ttl){col(C.green);font('bold',9);tx(sec,14,27);col(C.ink);font('bold',22);tx(ttl,14,37)}};
 const dd=(c,x)=>Math.ceil(c*x/22),wk=(c,x)=>Math.ceil(c*x/4.33);
 const F=[['Prospects',20],['Appointments',10],['Pitches',5],['Follow-ups',4],['Closures',1]];

 /* 1 cover */
 page();P.logo(20,16,16);
 box(14,44,182,150,C.navy,5);col([207,224,243]);font('bold',10);tx('MISSION 2027 REPORT',24,58);
 col(C.w);font('bold',30);tx(`${f1}'s road to`,24,74);col([255,211,107]);tx(title,24,88,{maxWidth:165});
 col([207,224,243]);font('normal',11);tx(`${nm}${br?'  |  Branch '+br:''}  |  ${S.cur.n} > ${t.n}`,24,100);
 pdfLadder(P,24,108,162,42,1);
 col(C.w);font('bold',40);tx(num(n),24,176);col([207,224,243]);font('normal',11);tx(`families to protect in 2027  |  ${days} days to start`,24,185);
 [['FYP target',sh(goal(t))],['Peak months',num(k.sv[0]+k.sv[2])+' customers'],['Average FYP',sh(S.avg)]].forEach(([l,x],i)=>kpi(14+i*61.3,202,58,l,x,i===1?C.green:C.ink));
 para('Your personal plan for 2027: club target, season strategy, monthly and weekly planners, sales frameworks and tracking tools. Built from your answers at the PadosiAgent stall.',14,236,182,10.5,C.mut);
 col(C.mut);font('normal',9);tx(dt,14,282);

 /* 2 contents (filled at the end) */
 page('Contents','What’s inside');const tocPage=pg;

 /* 3 letter */
 page('A note for you',`Dear ${f1},`,'A note for you');
 let y=para(`Thank you for planning your 2027 with us. You told us you are in ${S.cur.n} today and you want to reach ${title} in 2027. With an average first-year premium of ${fmt(S.avg)} per customer, that means protecting about ${num(n)} families in the year.`,14,50,182,11.5);
 y=para(`That number can feel big. It is not one number, though: it is ${num(k.pk)} customers in your busiest month and about ${num(k.reg)} in a regular month. On a peak working day it is ${num(k.dPk)} conversations with prospects. This report breaks the year into seasons, months, weeks and days so you always know your next step.`,14,y+5,182,11.5);
 y=para(`India buys most life insurance in two seasons: January to March, when families finish their tax saving before 31 March, and November to December, the festive and year-end season. Your plan puts ${Math.round((k.sv[0]+k.sv[2])/Math.max(1,n)*100)}% of your target into these five months, and uses the regular months to build referrals, service and skills.`,14,y+5,182,11.5);
 if(S.gaps.length)y=para(`You also told us what is missing today: ${S.gaps.map(i=>GAPS[i][0]).join(', ')}. Page "Your growth gaps" turns each one into an action.`,14,y+5,182,11.5);
 y=para(`Mission 2027 starts in ${days} days. Start on 1 January and you get the whole first peak season.`,14,y+5,182,11.5,C.green,'bold');
 col(C.ink);font('normal',11);tx('With best wishes,',14,y+14);font('bold',11);tx('Team PadosiAgent',14,y+21);P.logo(14,y+27,10);

 /* 4 glance */
 page('Your mission','Mission at a glance','Mission at a glance');
 [['FYP target',sh(goal(t))],['FYC target',sh(t.fyc)],['Average FYP',sh(S.avg)],['Families in 2027',num(n),C.green],['Peak month',num(k.pk)+' customers'],['Regular month',num(k.reg)+' customers']].forEach(([l,x,c],i)=>kpi(14+(i%3)*61.3,46+Math.floor(i/3)*23,58,l,x,c||C.ink));
 y=h2('Your club ladder',103);box(14,y,182,52,C.navy,3);pdfLadder(P,22,y+8,166,38,1);
 y=h2('What a late start costs',y+64);
 y=table(14,y,['If you start in','Share of year left','Extra load each month','Customers in first month'],[0,1,2,3,5].map(i=>{const R=SW.slice(i).reduce((a,b)=>a+b,0),r=[FULL[i],Math.round(R*100)+'%',i?'+'+lateCost(i)+'%':'-',num(Math.ceil(v[i]/R))];if(!i)r.hl=1;return r}),[50,42,48,42],['l','r','r','r'],9.5);
 para('Starting late does not shrink the target. The missed months move onto the months that remain, and missing January means missing part of the tax season.',14,y+7,182,9.5,C.mut);

 /* 5 qualification */
 page('Your mission','Club qualification check','Club qualification check');
 const life=t.life?(t.life[1]?`${t.life[0]} net lives OR ${t.life[1]} in-force lives`:`${t.life[0]} net lives`):'None shown in supplied chart';
 y=table(14,46,['Item','Your target'],[['Club',title],['Qualification route',t.or?'FYP OR FYC (either route; not added together)':t.life?'FYC + lives condition':'FYC only'],['FYP threshold',t.fyp?fmt(t.fyp):'Not stated (planning equivalent '+fmt(goal(t))+')'],['FYC threshold',fmt(t.fyc)],['Lives condition',life],['Your starting club',S.cur.n]],[56,126],['l','l'],10,9);
 if(t.n==='Corporate Club')y=para('Corporate Club FYC threshold in the supplied chart is above the MDRT FYC threshold, so MDRT recognition is crossed on this basis.',14,y+8,182,9.5,C.green,'bold');
 y=h2('How this plan was calculated',y+12);
 y=bullets(['Club thresholds come from the eligibility chart supplied for this calculator.','FYC is modelled at 25% of FYP. Where a club shows only FYC, the FYP figure is a planning equivalent, not an official threshold.','Customers needed = FYP target / your average FYP per customer, rounded up.','Months are weighted for the two peak seasons: Jan-Mar 42%, Apr-Oct 38%, Nov-Dec 20%.'],14,y,182);
 y=h2('Please confirm separately',y+6);
 bullets(['Renewal commission, lapse ratio and persistency conditions.','Policy eligibility, qualifying-year history and agency-year conditions.',t.life?'The full lives test: older handbooks also show a separate minimum net-lives condition.':'Any additional entry conditions for this club.','Rewards and benefits as per the current Central Office circulars.'],14,y,182);

 /* 6 seasons */
 page('Roadmap','Your season strategy','Season strategy');
 let x=14;SEAS.forEach((s,i)=>{const w=182*k.sv[i]/Math.max(1,n);fill(s.pk?C.green:C.navy);d.rect(x,46,w,12,'F');col(C.w);font('bold',9);if(w>25)tx(`${s.m}  |  ${Math.round(k.sv[i]/Math.max(1,n)*100)}%`,x+w/2,53.5,{align:'center'});x+=w});
 SEAS.forEach((s,i)=>{const yy=66+i*70;box(14,yy,182,64,s.pk?C.gbg:C.soft,3);col(s.pk?C.green:C.navy);font('bold',9);tx(s.m.toUpperCase(),20,yy+9);col(C.ink);font('bold',16);tx(s.k,20,yy+18);
  font('bold',26);col(s.pk?C.green:C.navy);tx(num(k.sv[i]),20,yy+36);col(C.mut);font('normal',9);tx(`customers  |  ${sh(k.sv[i]*S.avg)} FYP`,20,yy+42);tx(`about ${num(Math.ceil(k.sv[i]/s.ix.length))} a month`,20,yy+48);
  col(C.ink);font('bold',10);tx('Focus',92,yy+10);bullets(s.f,92,yy+17,98,9.5,s.pk?C.green:C.navy)});

 /* 7 roadmap */
 page('Roadmap','12-month roadmap','12-month roadmap');
 pdfChart(P,k,24,54,162,54);
 table(14,122,['Month','Season','New customers','FYP to book','Cumulative'],v.map((x,i)=>{const r=[FULL[i]+' 2027',PEAK(i)?'Peak':'Regular',num(x),sh(x*S.avg),Math.round(k.cum[i]/Math.max(1,n)*100)+'%'];if(PEAK(i))r.hl=1;return r}),[44,30,36,38,34],['l','l','r','r','r'],9.5);

 /* 8 funnel */
 page('Framework','Sales funnel framework','Sales funnel framework');
 F.forEach(([l,x],i)=>{const w=182-i*28,fx=14+(182-w)/2,yy=46+i*14;fill(i===4?C.gold:[11+i*2,63+i*8,135-i*18]);d.roundedRect(fx,yy,w,11,2,2,'F');col(i===4?C.ink:C.w);font('bold',10);tx(`${l}  ${num(k.pk*x)} in a peak month`,105,yy+7.3,{align:'center'})});
 y=table(14,122,['Stage','Peak month','Peak week','Peak day','Regular month','Regular day'],F.map(([l,x])=>[l,num(k.pk*x),num(wk(k.pk,x)),num(dd(k.pk,x)),num(k.reg*x),num(dd(k.reg,x))]),[36,30,28,26,32,30],['l','r','r','r','r','r'],9.5);
 y=h2('How to use it',y+10);
 bullets(['Benchmark ratio: 100 prospects > 50 appointments > 25 pitches > 20 follow-ups > 5 closures.','Track your real numbers every week. If one stage converts below the benchmark, fix that stage first.',`Raising your average FYP from ${sh(S.avg)} to ${sh(S.avg*1.2)} cuts the customers you need by about ${num(n-Math.ceil(goal(t)/(S.avg*1.2)))}.`],14,y,182);

 /* 9 daily */
 page('Framework','Daily execution framework','Daily execution framework');
 const Bk=[['9:30','Plan the day',"Review leads and today's targets",'15 min'],['10:00','Prospecting',`Contact ${dd(k.pk,20)} prospects on a peak day (${dd(k.reg,20)} regular)`,'60-75 min'],['11:30','Appointments and pitches',`Hold ${dd(k.pk,10)} appointments, give ${dd(k.pk,5)} pitches`,'60-90 min'],['16:00','Follow-ups and closing',`Do ${dd(k.pk,4)} follow-ups, close ${dd(k.pk,1)}`,'30-45 min'],['18:00','Update and post','Log leads, post on social media','15 min']];
 Bk.forEach(([tm,h,s,du],i)=>{const yy=46+i*19;col(C.navy);font('bold',12);tx(tm,14,yy+6);fill(C.green);d.circle(36,yy+4.5,1.6,'F');if(i<4){draw(C.line);d.setLineWidth(.4);d.line(36,yy+6.5,36,yy+21)}col(C.ink);font('bold',11);tx(h,42,yy+6);col(C.mut);font('normal',9.5);tx(s,42,yy+11.5);tx(du,196,yy+6,{align:'right'})});
 y=h2('Daily scorecard',150);
 table(14,y,['Activity','Peak day','Regular day','Actual'],[['Prospects contacted',dd(k.pk,20),dd(k.reg,20),''],['Appointments held',dd(k.pk,10),dd(k.reg,10),''],['Pitches given',dd(k.pk,5),dd(k.reg,5),''],['Follow-ups done',dd(k.pk,4),dd(k.reg,4),''],['Policies closed',dd(k.pk,1),dd(k.reg,1),''],['Social media post',1,1,''],['Leads logged','All','All','']],[74,36,36,36],['l','r','r','r'],10);
 para('Suggested schedule. About 2.5 to 3.5 focused sales hours a day. Adjust the clock times to your area.',14,262,182,9,C.mut);

 /* 10 weekly */
 page('Framework','Weekly rhythm','Weekly rhythm');
 y=table(14,46,['Day','Focus','Peak-week share'],[['Monday','Plan the week, build prospect list','Prospects '+num(Math.ceil(wk(k.pk,20)*.25))],['Tuesday','Prospecting and appointment booking','Appointments '+num(Math.ceil(wk(k.pk,10)*.3))],['Wednesday','Appointments and pitches','Pitches '+num(Math.ceil(wk(k.pk,5)*.35))],['Thursday','Appointments and pitches','Pitches '+num(Math.ceil(wk(k.pk,5)*.35))],['Friday','Follow-ups and closing','Closures '+num(Math.ceil(wk(k.pk,1)*.5))],['Saturday','Referrals, review, social media','Follow-ups '+num(Math.ceil(wk(k.pk,4)*.4))]],[34,96,52],['l','l','r'],10,9);
 y=h2('Weekly targets  (peak / regular)',y+10);
 F.forEach(([l,x],i)=>kpi(14+i*36.8,y,34,l,num(wk(k.pk,x))+' / '+num(wk(k.reg,x)),i===4?C.green:C.ink));
 y=h2('Saturday review checklist',y+32);
 bullets(['Did I hit my weekly closure target? If not, which stage fell short?','Which 5 prospects are closest to closing next week?','Who gave me referrals this week, and have I thanked them?','Is my prospect list ready for Monday?',"Am I on track for this month's target?"],14,y,182,10);

 /* 11 gaps */
 page('Personal','Your growth gaps','Your growth gaps');
 const gs=S.gaps.length?S.gaps:GAPS.map((_,i)=>i);
 col(C.mut);font('normal',9.5);tx(S.gaps.length?`You told us these ${gs.length} things are missing today. Here is what each one means for your mission.`:'You did not pick specific gaps. Use this page as a checklist.',14,44);
 gs.forEach((gi,i)=>{const[g,ic,w,act]=GAPS[gi],c=i%2,r=Math.floor(i/2),bx=14+c*92,by=50+r*38;box(bx,by,88,34,c===r%2?C.gbg:C.soft,2.5);col(C.green);font('bold',10.5);tx(g,bx+5,by+8,{maxWidth:80});para(w(k),bx+5,by+15,78,8.8,C.ink);col(C.navy);font('bold',8.8);const al=d.splitTextToSize('Action: '+clean(act),78);d.text(al,bx+5,by+26)});

 /* 12 needs */
 page('Framework','Customer needs framework','Customer needs framework');
 y=table(14,46,['Need','Question to open with','Listen for'],[['Family protection','If something happened to you, how would the family manage?','Dependants, loans'],['Child education','What would you like your child to study?','Child age, goals'],['Retirement','At what age do you want to stop working?','Age, savings today'],['Tax saving','Have you planned tax saving before 31 March?','Salary, current plans'],['Health','How are medical costs covered today?','Family size, cover'],['Savings goals','What big expense is coming in 3-5 years?','House, marriage, car']],[40,96,46],['l','l','l'],9,9);
 y=h2('5-step conversation',y+12);
 [['Connect','Build trust: neighbour, referral or community link.'],['Discover','Ask the need questions above. Listen more than you talk.'],['Show the gap','Compare what they have with what the family needs.'],['Present','Offer one clear solution for the biggest need.'],['Close and follow up','Ask for the decision. Fix the next date if not today.']].forEach(([h,s],i)=>{const yy=y+i*14;box(14,yy,182,12,i%2?C.w:C.soft,2);col(C.green);font('bold',14);tx(String(i+1),20,yy+8.2);col(C.ink);font('bold',10.5);tx(h,30,yy+7.8);col(C.mut);font('normal',9.5);tx(s,72,yy+7.8)});

 /* 13 objections */
 page('Framework','Handling common objections','Handling objections');
 [['"I already have a policy."','Review it together. Is the cover enough for today\'s income, loans and goals? Most families are under-insured.'],['"I\'ll think about it."','Ask what is holding them back. Answer that one point, then fix a date to decide.'],['"Returns are low."','Protection first, savings second. Compare the plan with the family\'s need, not with market returns.'],['"I don\'t have money right now."','Start with a smaller premium. Show what waiting a year costs in cover and age.'],['"My relative is an agent."','Offer service and advice anyway. Trust is earned over time; stay in touch.'],['"I\'ll buy online."','Explain your after-sales help: servicing, nominee updates and claim support at the door.']].forEach(([o,r],i)=>{const yy=46+i*36;box(14,yy,182,31,i%2?C.soft:C.nbg,3);col(C.navy);font('bold',12);tx(o,20,yy+10);para(r,20,yy+18,170,10,C.ink)});

 /* 14 referrals */
 page('Framework','Make customers your marketers','Customer referral framework');
 box(14,44,182,30,C.gbg,3);col(C.green);font('bold',9);tx('YOUR REFERRAL POTENTIAL',20,52);col(C.ink);font('bold',22);tx(`${num(n)} customers x 2 = ${num(n*2)} warm leads`,20,64);
 y=h2('When to ask',86);y=bullets(['At policy delivery, when the customer is happiest.','After you help with a claim or service request.','At the yearly policy review.'],14,y,182,10.5);
 y=h2('How to ask',y+6);box(14,y,182,24,C.soft,3);para('"I am glad I could help your family. Who are two people you care about who should also be protected? I will take care of them the same way."',20,y+9,170,10.5,C.ink,'italic');
 y=h2('Thank, track and repeat',y+34);bullets(['Thank every referrer within 24 hours, whether or not the referral buys.','Log every referral in the referral tracker in this report.','Share an update with the referrer once the family is protected.'],14,y,182,10.5);

 /* 15 after-sales */
 page('Framework','After-sales service calendar','After-sales service');
 table(14,46,['When','What to do','Why it matters'],[['Day 1-7','Welcome call; explain the policy document','Builds trust early'],['Every birthday','Personal wish by call or WhatsApp','Stays top of mind'],['15 days before due','Premium reminder','Keeps policies in force'],['Policy anniversary','Yearly review of cover and goals','Opens new needs'],['Festivals','Greetings to the whole family','Warm relationship'],['Any claim','Be there; help with forms','The moment they remember'],['Every quarter','Share a useful update','Gives a reason to talk']],[40,82,60],['l','l','l'],9.5,10);
 para('A customer served well renews, refers and buys again. The regular months (April to October) are the best time to build this habit.',14,130,182,10,C.mut);

 /* 16 digital */
 page('Framework','Digital presence checklist','Digital presence checklist');
 [['Google listing',['Create a Google Business Profile with your office address','Add photos, working hours and mobile number','Ask happy customers for reviews every week']],['Website and digital card',['One page with your photo, services and contact','Share your digital card after every meeting']],['Social media',['Post 5 times a week: tips, wishes, customer stories','Reply to every comment within a day']],['WhatsApp',['Use broadcast lists for festival greetings and tips','Never send more than 2 messages a week to a contact']]].forEach(([h,items],i)=>{const yy=46+i*52;box(14,yy,182,46,i%2?C.soft:C.nbg,3);col(C.navy);font('bold',12);tx(h,20,yy+10);items.forEach((s,j)=>{draw(C.navy);d.setLineWidth(.4);d.roundedRect(20,yy+16+j*9,4,4,.8,.8,'S');col(C.ink);font('normal',10);tx(s,28,yy+19.4+j*9)})});

 /* 17 products: tools table + the site's live plans + register link + sales QR */
 page('PadosiAgent','PadosiAgent tools for your mission','PadosiAgent tools');
 y=table(14,46,['Module','What it does for your mission','Funnel stage'],[['Digitalization','Website and digital card build trust','Prospects, pitches'],['Digital Marketing','Brings new prospects to you','Prospects'],['1 Click Social Media','Keeps you visible every day','Prospects, follow-ups'],['1 Click Business Tools','Leads, follow-ups, daily planning','Follow-ups, closures'],['1 Click AI Tools','Content and pitch preparation','Pitches']],[50,86,46],['l','l','l'],9.5,9);
 y=h2('PadosiAgent plans',y+12);
 const PL=S.plans,labs=[];PL.forEach(p=>Object.keys(p.features||{}).forEach(l=>{if(!labs.includes(l))labs.push(l)}));
 const prow=[['Price + GST',...PL.map(p=>sh((+p.price||0)*1.18))],...labs.map(l=>[l,...PL.map(p=>p.features&&p.features[l]?'Yes':'-')])];
 const BOT=228,rh=Math.max(6,Math.min(9,(BOT-y-8)/prow.length)); // shrink rows to keep the sales block on this page
 y=table(14,y,['Module',...PL.map(p=>p.name)],prow,[50,...PL.map(()=>132/PL.length)],['l',...PL.map(()=>'r')],rh<8?8.5:9.5,rh);
 if(y>BOT){page('PadosiAgent','PadosiAgent plans');y=38}
 const by=y+8;box(14,by,182,46,C.soft,3);fill(C.w);d.rect(17,by+3,40,40,'F');P.qr(S.salesQrUrl,21,by+7,32);
 col(C.ink);font('bold',14);tx('Talk to sales',64,by+12);col(C.mut);font('normal',9.5);tx('Scan to chat with our sales team on WhatsApp',64,by+18.5,{maxWidth:126});
 draw(C.line);d.setLineWidth(.3);d.line(64,by+24,190,by+24);
 col(C.green);font('bold',12);tx('Register now',64,by+31.5);const lw=d.getTextWidth('Register now');
 col(C.navy);font('normal',9.5);tx(S.regUrl,64,by+38);const uw=Math.min(126,d.getTextWidth(S.regUrl));
 if(S.regUrl)d.link(64,by+26.5,Math.max(lw,uw),13,{url:S.regUrl});

 /* monthly planners */
 FULL.forEach((mo,i)=>{const c=v[i],pk=PEAK(i),se=SEAS.find(s=>s.ix.includes(i));page(`Monthly planner  |  ${pk?'Peak season':'Regular month'}  |  Month ${i+1} of 12`,mo+' 2027',i===0?'Monthly planners, Jan to Dec':null);
  [['Customers',num(c),C.green],['FYP to book',sh(c*S.avg)],['Cumulative target',num(k.cum[i])],['Year done',Math.round(k.cum[i]/Math.max(1,n)*100)+'%']].forEach(([l,x,cc],j)=>kpi(14+j*46,44,43,l,x,cc||C.ink,j===0&&pk?C.gbg:null));
  box(14,70,182,20,pk?C.gbg:C.soft,2.5);col(pk?C.green:C.navy);font('bold',9);tx('FOCUS  |  '+se.k.toUpperCase(),19,77);col(C.ink);font('normal',9.5);tx(clean(se.f[se.ix.indexOf(i)%se.f.length]),19,84.5,{maxWidth:172});
  let yy=h2('Weekly split',102);
  yy=table(14,yy,['Week','Prospects','Appointments','Pitches','Follow-ups','Closures'],[1,2,3,4].map(w=>['Week '+w,...F.map(([_,x])=>num(Math.ceil(c*x/4)))]).concat([Object.assign(['Month total',...F.map(([_,x])=>num(c*x))],{hl:1,b:1})]),[32,30,30,30,30,30],['l','r','r','r','r','r'],9.5);
  yy=h2('Month-end review',yy+12);
  [['Customers closed',`of ${num(c)}`],['FYP booked',`of ${sh(c*S.avg)}`],['Best lead source',''],['Biggest drop in the funnel',''],["What I'll change next month",'']].forEach(([l,r],j)=>{const ry=yy+j*11;col(C.ink);font('normal',10);tx(l,14,ry+5);draw(C.line);d.setLineWidth(.3);d.line(70,ry+6,170,ry+6);col(C.mut);font('normal',9);tx(r,196,ry+5,{align:'right'})});
  yy=h2('Notes',yy+64);lines(14,yy+3,182,5,9)});

 /* weekly planners for peak seasons */
 const DAYS=['Mon','Tue','Wed','Thu','Fri','Sat'],fd=x=>x.toLocaleDateString('en-IN',{day:'numeric',month:'short'});
 const mondays=[];for(let dt2=new Date(2027,0,4);dt2.getFullYear()===2027;dt2=new Date(dt2.getFullYear(),dt2.getMonth(),dt2.getDate()+7))if(PEAK(dt2.getMonth()))mondays.push(new Date(dt2));
 mondays.forEach((mon,wi)=>{const mi=mon.getMonth(),c=v[mi],sat=new Date(mon.getFullYear(),mon.getMonth(),mon.getDate()+5),s1=mi<3;
  page(`${s1?'Peak season 1':'Peak season 2'}  |  Week ${wi+1} of ${mondays.length}  |  ${wi===0?'1 Jan':fd(mon)} - ${fd(sat)}`,`Week of ${fd(mon)}`,wi===0?'Peak-season weekly planners':null);
  F.forEach(([l,x],i)=>kpi(14+i*36.8,44,34,l,num(wk(c,x)),i===4?C.green:C.ink));
  let yy=h2('Daily tracker  (write your actual numbers)',74);const yt=yy;
  yy=table(14,yy,['Day','Prospects','Appts','Pitches','Follow-ups','Closures'],DAYS.map((dy,i)=>[dy+'  '+fd(new Date(mon.getFullYear(),mon.getMonth(),mon.getDate()+i)),'','','','','']).concat([Object.assign(['Week target',...F.map(([_,x])=>num(wk(c,x)))],{hl:1,b:1})]),[42,28,28,28,28,28],['l','r','r','r','r','r'],9.5,9);
  let cx=14;draw(C.line);[42,28,28,28,28].forEach(w=>{cx+=w;d.line(cx,yt+8,cx,yy)});
  yy=h2('Top 5 prospects to close this week',yy+11);
  yy=grid(14,yy,['#','Name','Mobile','Need','Next step'],[10,52,36,40,44],5,9,1);
  yy=h2('Wins and lessons',yy+11);lines(14,yy+4,182,4,9)});

 /* season reviews */
 [['Peak season 1 review','January to March',[0,1,2]],['Mid-year review','April to June',[3,4,5]],['Regular season review','July to October',[6,7,8,9]],['Year-end review','November to December',[10,11]]].forEach(([h,m,ix],ri)=>{page('Review  |  '+m,h,ri===0?'Season reviews':null);
  let yy=table(14,46,['Month','Customers target','Actual','Gap','FYP target','FYP actual'],ix.map(i=>[FULL[i],num(v[i]),'','',sh(v[i]*S.avg),'']).concat([Object.assign(['Total',num(ix.reduce((s,i)=>s+v[i],0)),'','',sh(ix.reduce((s,i)=>s+v[i],0)*S.avg),''],{hl:1,b:1})]),[36,32,26,24,34,30],['l','r','r','r','r','r'],9.5,9);
  ['What worked','What I need to fix','My focus for the next season'].forEach((l,j)=>{const yb=yy+13+j*62;col(C.ink);font('bold',11.5);tx(l,14,yb);lines(14,yb+10,182,6,8.5)})});

 /* tools */
 for(let j=0;j<4;j++){page(`Tool  |  Prospect list ${j+1} of 4`,'Prospect list',j===0?'Prospect lists (100 names)':null);col(C.mut);font('normal',9.5);tx(`Peak month need: ${num(k.pk*20)} prospects. Keep 100 fresh names here at all times.`,14,43);grid(14,47,['#','Name','Mobile','Source','Need','Next step','Status'],[10,40,28,24,28,30,22],25,9,j*25+1)}
 page('Tool','Referral tracker','Trackers and logs');grid(14,46,['#','Referred by','Prospect name','Mobile','Date','Status'],[10,40,44,30,24,34],25,9,1);
 for(let j=0;j<2;j++){page(`Tool  |  Page ${j+1} of 2`,'Follow-up log');grid(14,46,['Date','Name','Product discussed','Next follow-up','Outcome'],[22,44,44,30,42],25,9)}
 page('Tool','Appointment log');grid(14,46,['Date','Time','Name','Place','Purpose','Result'],[22,16,40,34,36,34],25,9);
 for(let j=0;j<2;j++){page(`Tool  |  Page ${j+1} of 2`,'Policy closure register');col(C.mut);font('normal',9.5);tx(`Target: ${num(n)} customers and ${sh(goal(t))} FYP in 2027.`,14,43);grid(14,47,['#','Customer','Plan','FYP','Date','Running total'],[10,48,40,28,24,32],25,9,j*25+1)}
 page('Tool','Customer service calendar');grid(14,46,['Customer','Birthday','Anniversary','Premium due','Last contact'],[50,32,32,34,34],25,9);

 /* scorecard */
 page('Tool','Annual scorecard','Annual scorecard');
 table(14,46,['Month','Customers target','Customers actual','FYP target','FYP actual','On track?'],FULL.map((mo,i)=>{const r=[mo,num(v[i]),'',sh(v[i]*S.avg),'',''];if(PEAK(i))r.hl=1;return r}).concat([Object.assign(['Year',num(n),'',sh(goal(t)),'',''],{b:1})]),[34,32,32,30,30,24],['l','r','r','r','r','r'],9.5,9);
 para('Fill this in on the last day of every month. Two months below target in a row: go back to the funnel framework and find the weak stage.',14,174,182,9.5,C.mut);

 /* first 30 days */
 page('Roadmap','Your first 30 days','First 30 days');
 const jan=v[0];y=46;[['Week 1  (1-9 Jan)','Build a list of 100 prospects. Finish your digital profile.'],['Week 2','Start the daily schedule. Book '+num(wk(jan,10))+' appointments.'],['Week 3','Give '+num(wk(jan,5))+' pitches. Post on social media daily.'],['Week 4','Close '+num(wk(jan,1))+' or more. Run your January review.']].forEach(([w,s],i)=>{box(14,y+i*16,182,13,i%2?C.w:C.gbg,2);col(C.green);font('bold',10.5);tx(w,19,y+i*16+8.4);col(C.ink);font('normal',10.5);tx(s,64,y+i*16+8.4)});
 y=h2('Daily non-negotiables in January',y+76);
 bullets([`${dd(jan,20)} prospect contacts every working day.`,`${dd(jan,10)} appointments booked or held.`,'One social media post.','Every lead logged the same day.','Ten minutes planning tomorrow.'],14,y,182,10.5);

 /* commitment */
 page('Commitment','My Mission 2027 commitment','My commitment');
 box(14,46,182,40,C.gbg,3);col(C.ink);font('normal',12);tx(`I, ${nm}, commit to reaching`,20,58);font('bold',20);col(C.green);tx(title,20,70);col(C.ink);font('normal',12);tx(`by December 2027, by protecting ${num(n)} families.`,20,80);
 [['My reason (why this matters to me)',4],['How I will reward myself when I qualify',3],['Who will hold me accountable',2]].forEach(([l,kk],i)=>{const yb=102+i*46;col(C.ink);font('bold',11.5);tx(l,14,yb);lines(14,yb+10,182,kk,9)});
 col(C.ink);font('normal',10);tx('Signature',14,262);draw(C.line);d.line(36,263,110,263);tx('Date',124,262);d.line(136,263,196,263);

 /* notes */
 page('Next steps','Notes and next steps','Notes and next steps');
 lines(14,50,182,15,9);
 box(14,196,182,46,C.navy,3);P.pin(20,203,16);col([255,211,107]);font('bold',14);tx(`${f1}, Mission 2027 starts in ${days} days.`,38,212);col(C.w);font('normal',10);
 const nl=d.splitTextToSize(clean('Talk to the PadosiAgent team at the stall about digital presence, marketing, social media, business tools, AI tools and training for your mission.'),150);d.text(nl,38,220);
 col([255,211,107]);font('bold',10.5);tx(S.stall||'Visit PadosiAgent Stall',38,Math.min(238.5,222.5+nl.length*4.6),{maxWidth:150});
 para('This report is a planning estimate based on your answers and the club slab chart supplied. Final eligibility, rewards and benefits follow current club rules and circulars. PadosiAgent is independent and not affiliated with LIC.',14,252,182,8.5,C.mut);

 /* contents + footers */
 const N=d.getNumberOfPages();d.setPage(tocPage);
 toc.forEach(([s,p],i)=>{const yy=50+i*9.2;col(C.ink);font('normal',11);tx(s,14,yy);col(C.green);font('bold',11);tx(String(p),196,yy,{align:'right'});draw(C.line);d.setLineWidth(.2);d.line(14,yy+3,196,yy+3)});
 for(let i=2;i<=N;i++){d.setPage(i);col(C.mut);font('normal',7.5);tx('Planning estimate. Final eligibility follows current club rules and circulars. PadosiAgent is independent and not affiliated with LIC.',14,289);tx(`Page ${i} of ${N}`,196,289,{align:'right'})}
 return N}

/* ---------- public API ---------- */
const newDoc=()=>{const J=window.jspdf&&window.jspdf.jsPDF;if(!J)throw new Error('jsPDF not loaded');return new J({unit:'mm',format:'a4'})};
function run(I,d,T,family){S=state(I);try{hookDoc(d,T,family);return render(d)}finally{S=null}}

window.MdrtReportKit={
 async build(I){I=I||{};const lang=String(I.lang||'en').toLowerCase(),en=lang==='en',d=newDoc();let family=null;
  if(!en){family=FONT[lang.split(/[-_]/)[0]]||'Noto Sans';
   if(document.fonts&&document.fonts.load){const sample=Object.values(I.dict||{}).join(' ').slice(0,6000)+' Aa1';
    await Promise.all(['400','700'].map(w=>document.fonts.load(`${w} 40px "${family}"`,sample).catch(()=>null)))}}
  run(I,d,makeT(I,en?null:(I.dict||{}),null,en),family);
  return d.output('blob')},
 collect(I){I=I||{};const rec=new Set();run(I,newDoc(),makeT(I,null,rec,true),null);return[...rec]}
};
})();

const m=/^\s*[-*+]\s+(.*)$/,g=/^\s*\d+[.)]\s+(.*)$/;function $(c){const t=c.replace(/\r\n/g,`
`).split(`
`),e=[];let o=[];const i=()=>{o.length&&(e.push({type:"paragraph",text:o.join(`
`)}),o=[])};for(let n=0;n<t.length;n+=1){const s=t[n],a=s.match(/^\s*```\s*([a-z0-9+#-]*)\s*$/i);if(a){i();const l=[];for(n+=1;n<t.length&&!/^\s*```\s*$/.test(t[n]);)l.push(t[n]),n+=1;e.push({type:"code",lang:a[1]??"",code:l.join(`
`)});continue}if(!s.trim()){i();continue}if(/^\s*([-*_])\1{2,}\s*$/.test(s)){i(),e.push({type:"rule"});continue}const h=s.match(/^(#{1,6})\s+(.*)$/);if(h){i(),e.push({type:"heading",level:h[1].length,text:h[2].trim()});continue}const r=s.match(/^\s*>\s?(.*)$/);if(r){i();const l=[r[1]];for(;n+1<t.length&&/^\s*>\s?/.test(t[n+1]);)n+=1,l.push(t[n].replace(/^\s*>\s?/,""));e.push({type:"quote",text:l.join(`
`)});continue}const p=s.match(m),u=s.match(g);if(p||u){i();const l=!!u,d=[(p??u)[1]];for(;n+1<t.length;){const f=t[n+1].match(l?g:m);if(!f)break;d.push(f[1]),n+=1}e.push({type:"list",ordered:l,items:d});continue}o.push(s)}return i(),e}function k(c){const t=/(`[^`]+`)|(\*\*[^*]+\*\*)|(\*[^*]+\*)|(\[[^\]]+\]\([^)\s]+\))/g,e=[];let o=0;for(const i of c.matchAll(t)){const n=i.index??0;n>o&&e.push({kind:"text",value:c.slice(o,n)});const s=i[0];if(s.startsWith("`"))e.push({kind:"code",value:s.slice(1,-1)});else if(s.startsWith("**"))e.push({kind:"bold",value:s.slice(2,-2)});else if(s.startsWith("*"))e.push({kind:"italic",value:s.slice(1,-1)});else{const a=s.match(/^\[([^\]]+)\]\(([^)\s]+)\)$/);let h=!1;try{const{protocol:r}=new URL(a[2],"https://example.invalid");h=["https:","http:","mailto:"].includes(r)}catch{}e.push(h?{kind:"link",value:a[1],href:a[2]}:{kind:"text",value:s})}o=n+s.length}return o<c.length&&e.push({kind:"text",value:c.slice(o)}),e}function w(c){return c.map(t=>{switch(t.type){case"heading":return`## ${t.text??""}`;case"list":return(t.items??[]).map((e,o)=>`${t.ordered?`${o+1}.`:"-"} ${e}`).join(`
`);case"code":return`\`\`\`${t.lang??""}
${t.code??""}
\`\`\``;case"table":{const e=t.head??[],o=t.rows??[];return[`| ${e.join(" | ")} |`,`| ${e.map(()=>"---").join(" | ")} |`,...o.map(i=>`| ${i.join(" | ")} |`)].join(`
`)}default:return t.text??""}}).filter(Boolean).join(`

`)}export{k as a,w as b,$ as p};

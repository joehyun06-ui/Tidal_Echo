/* Private protocol. Only these two trusted static scripts are evaluated.
 * Provider replies are values. No Python callables, files or network in this context. */
globalThis.structuredClone=value=>JSON.parse(JSON.stringify(value));
let resume;
function ask(type,data){
  return new Promise(accept=>{
    globalThis.eventJSON=JSON.stringify({type,data});
    resume=accept;
  });
}
function piSend(value){
  globalThis.eventJSON='';
  const next=resume;
  resume=null;
  next(JSON.parse(value));
}
function piStart(json){
  const {provider,payload,remaining,tools:definitions}=JSON.parse(json);
  const tools=definitions.map(t=>({...t,label:t.name,execute:async(id,args)=>{
    const r=await ask('tool',{name:t.name,args});
    return {content:[{type:'text',text:JSON.stringify(r)}],details:{finish:!!r.finish}};
  }}));
  const model={provider,id:provider,api:'guiting'};
  let count=0;
  async function stream(_model,context){
    const raw=await ask('provider',context.messages.filter(m=>m.role==='toolResult').map(m=>m.content[0].text));
    count++;
    let decision;
    try{decision=JSON.parse(raw.trim().replace(/^```(?:json)?\s*|\s*```$/gi,''))}catch{}
    const content=[{type:'toolCall',id:'op-'+count,name:decision?.action||'invalid',arguments:decision?.args||{}}];
    const reply={role:'assistant',content,api:model.api,model:provider,provider,timestamp:Date.now(),stopReason:'toolUse'};
    return {result:async()=>reply,async *[Symbol.asyncIterator](){yield {type:'done',message:reply}}};
  }
  const config={model,convertToLlm:m=>m,toolExecution:'sequential',
    async finishTurn({toolResults}){
      const reply=toolResults[0];
      if(!reply||reply.isError)await ask('invalid',{reason:'invalid_tool'});
      if(count>=remaining||reply?.details?.finish)return {action:'end'};
    }};
  const user={role:'user',content:[{type:'text',text:payload}],timestamp:Date.now()};
  Pi.runAgentLoop([user],{messages:[],tools},config,async()=>{},undefined,stream)
    .then(()=>{globalThis.eventJSON='{"type":"done"}'})
    .catch(()=>{globalThis.eventJSON='{"type":"failed"}'});
}
globalThis.piStart=piStart;
globalThis.piSend=piSend;

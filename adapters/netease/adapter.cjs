/* Private stdin/stdout adapter. The room and invite mapping follows
 * yanceydaisy/ncm-resonance (MIT, see LICENSE.ncm-resonance).
 * No HTTP server, generic SDK access, chat output, or background model. */
'use strict';
const {createInterface} = require('node:readline');
const numeric = value => /^[1-9]\d{0,19}$/.test(String(value)) ? String(value) : '';
const label = (v, n=96) => typeof v === 'string' ? v.replace(/[\x00-\x1f\x7f]/g, ' ').trim().slice(0,n) : '';
const failed = code => { throw new Error(code); };

function children(value, depth=0) {
  if (depth > 6 || !value || typeof value !== 'object') return '';
  for (const [key,v] of Object.entries(value)) {
    if (key.toLowerCase() === 'nativeurl' && typeof v === 'string') return v;
    const nested = children(v, depth+1);
    if (nested) return nested;
  }
  return '';
}
function messages(obj, depth=0) {
  if (!obj || depth > 5) return [];
  if (Array.isArray(obj)) {
    if (obj.some(x => typeof x?.msg === 'string')) return obj;
    for (const child of obj) {
      const found = messages(child, depth+1);
      if (found.length) return found;
    }
  }
  for (const k of ['msgs','messages','data']) {
    const found = messages(obj[k], depth+1);
    if (found.length) return found;
  }
  return [];
}
// Only inspect the single allowed contact's recent native invitations.
// The IPC response contains neither private messages nor arbitrary URLs.
function invitation(body, peer, own, since, now=Date.now()) {
  for (const item of messages(body).filter(Boolean).sort((a,b)=>Number(b.time)-Number(a.time))) {
    const ts = Number(item.time) * (Number(item.time)<1e10 ? 1000 : 1);
    if (!Number.isFinite(ts) || ts < Math.max(since, now-300000) || ts > now+10000) continue;
    if (item.type != null && Number(item.type) !== 23) continue;
    if (typeof item.msg!=='string' || item.msg.length>65536) continue;
    const sender = item.fromUser?.userId ?? item.fromUserId;
    const recipient = item.toUser?.userId ?? item.toUserId;
    if (sender != null && String(sender)!==peer || recipient != null && String(recipient)!==own) continue;
    try {
      let url = children(JSON.parse(item.msg));
      for (let i=0; i<3 && /%[0-9a-f]{2}/i.test(url); i++) url = decodeURIComponent(url);
      if (!/^(?:orpheus:\/\/|https:\/\/(?:[a-z0-9-]+\.)*music\.163\.com\/)/i.test(url)
          || !/listenTogether/i.test(url)) continue;
      const rooms = [...url.matchAll(/[?&]roomId=([^&#]*)/ig)];
      if (rooms.length!==1) continue;
      const room = rooms[0][1];
      const inviters = [...url.matchAll(/[?&]inviterId=([^&#]*)/ig)];
      if (!room || !/^[A-Za-z0-9_.:=+/-]{1,180}$/.test(room)) continue;
      if (inviters.some(m=>m[1]!==peer) || (!inviters.length && String(sender)!==peer)) continue;
      return {room, ts};
    } catch { /* unrelated or malformed message */ }
  }
  return {};
}

function playback(body) {
  const data = body.data || {}, c = data.playCommand || {}, p = data.playlist || {};
  const song = numeric(c.targetSongId);
  const normalized = typeof c.playStatus==='string' ? c.playStatus.trim().toUpperCase() : '';
  const status = ['PLAY','PAUSE'].includes(normalized) ? normalized : 'UNKNOWN';
  const order = p.displayList?.result;
  const list = songIds(order) || [];
  const index = list.indexOf(song);
  const next = p.playMode==='ORDER_LOOP' && index>=0 && list.length>1 ? list[(index+1)%list.length] : '';
  const seq = c.serverSeq == null ? null : Number(c.serverSeq);
  return {song, status, ms:Math.min(86400000,Math.max(0,Math.floor(Number(c.progress)||0))),
    seq:Number.isSafeInteger(seq) ? seq : null, next:next===song ? '' : next};
}

// Metadata only. Never relay the raw search object, URLs, privileges or lyrics.
function tracks(raw,limit) {
  if (!Array.isArray(raw)) failed('network');
  const seen=new Set(), result=[];
  for(const item of raw.slice(0,limit)){
    const id=numeric(item?.id), title=label(item?.name), artists=item?.ar || item?.artists;
    if(!id || !title || seen.has(id)) continue;
    seen.add(id);
    result.push({id,title,artist:Array.isArray(artists)?label(artists.map(a=>a?.name).filter(Boolean).join(' / ')):'',
      album:label((item.al || item.album)?.name),duration:Math.min(86400000,Math.max(0,Math.floor(Number(item.dt || item.duration)||0)))});
  }
  return result;
}
function songIds(values) {
  if(!Array.isArray(values) || values.length>5000) return null;
  const ids=values.map(value=>(typeof value==='string'||Number.isSafeInteger(value))?numeric(value):'');
  return ids.every(Boolean)?ids:null;
}
function queueSnapshot(body,own) {
  const playlist=body.data?.playlist || {};
  const ids=songIds(playlist.displayList?.result);
  if(!ids) return null; // Never truncate a list before replacing it.
  const random=songIds(playlist.randomList==null?[]:playlist.randomList.result);
  const versions=playlist.version, vector=Object.create(null);
  let valid=Array.isArray(versions) && versions.length<=64;
  if(valid) for(const entry of versions){
    const who=numeric(entry?.userId), version=entry?.version;
    if(!who || Object.hasOwn(vector,who) || !['number','string'].includes(typeof version) || !/^\d+$/.test(String(version)) ||
       !Number.isSafeInteger(Number(version)) || Number(version)>=Number.MAX_SAFE_INTEGER){valid=false;break;}
    vector[who]=Number(version);
  }
  // The entire vector stays within the relay. Only our account can advance its own version.
  return {ids,mode:label(playlist.playMode,32),random:random || [],
    versions:valid?vector:null,version:valid&&random&&numeric(own)?(vector[own]??0):null};
}

function resultError(e) {
  const code = Number(e?.body?.code ?? e?.status);
  if ([301,302,401].includes(code)) return 'expired';
  if ([429,503,509].includes(code)) return 'limited';
  return 'network';
}
async function run(sdk, req) {
  const {op, args:q={}, cookie={}} = req;
  async function call(name, params={}, jar=cookie) {
    let result;
    try { result = await sdk[name]({...params, cookie:{...jar}}); }
    catch (e) { failed(resultError(e)); }
    if (Number(result?.body?.code)!==200) failed(resultError(result));
    return result.body;
  }
  if (op==='qr') {
    const key = (await call('login_qr_key')).data?.unikey;
    if (typeof key!=='string' || !/^[A-Za-z0-9_=-]{6,256}$/.test(key)) failed('network');
    const image = (await call('login_qr_create',{key,qrimg:true})).data?.qrimg;
    if (!image?.startsWith('data:image/png;base64,') || image.length>40000) failed('network');
    return {key,image};
  }
  if (op==='check') {
    const res = await sdk.login_qr_check({key:q.key});
    const code = Number(res?.body?.code);
    if ([800,801,802].includes(code)) return {code};
    if (code!==803) failed('network');
    const jar = {};
    for (const line of res.cookie || []) {
      const m = /^\s*(MUSIC_U|__csrf|__remember_me|NMTID)=([^;\s]{1,4096})/i.exec(line);
      if (m) jar[m[1]]=m[2];
    }
    if (!jar.MUSIC_U) failed('expired');
    const acct = await call('user_account',{},jar);
    const id = numeric(acct.account?.id || acct.profile?.userId);
    if (!id) failed('expired');
    return {code,account:{id,name:label(acct.profile?.nickname)||id},cookie:jar};
  }
  if (!cookie.MUSIC_U) failed('expired');
  if (op==='follows') {
    const out = await call('user_follows',{uid:q.own,limit:50});
    return (out.follow || []).slice(0,50).map(u=>({id:numeric(u.userId),name:label(u.nickname)})).filter(u=>u.id);
  }
  const roomId = q.room;
  switch (op) {
    case 'status': {
      const res = await call('listentogether_status');
      const data = res.data || res;
      if (typeof data.inRoom!=='boolean' && typeof res.inRoom!=='boolean') failed('network');
      if (!(data.inRoom || res.inRoom)) return {room:''};
      const id = data.roomInfo?.roomId || res.roomInfo?.roomId || data.roomId || res.roomId;
      return {room:id ? String(id) : '?'};
    }
    case 'invite': {
      if (!numeric(q.peer) || q.peer===q.own) failed('invalid');
      const body = await call('msg_private_history',{uid:q.peer,limit:8});
      return invitation(body,q.peer,q.own,q.since);
    }
    case 'join': {
      const res = await call('listentogether_accept',{roomId,inviterId:q.peer});
      const actual = res.data?.roomInfo?.roomId ?? res.data?.roomId;
      if (actual && String(actual)!==roomId) failed('other_room');
      return {};
    }
    case 'playing': {
      const body=await call('listentogether_sync_playlist_get',{roomId});
      return {...playback(body),queue:queueSnapshot(body,q.own)};
    }
    case 'search': {
      const keywords=label(q.keywords,64);
      if(!keywords) failed('invalid');
      const res=await call('cloudsearch',{keywords,type:1,limit:20,offset:0});
      return tracks(res.result?.songs ?? (res.result?.songCount===0 ? []:null),20);
    }
    case 'details': {
      const ids=songIds(q.ids);
      if(!ids?.length || ids.length>20) failed('invalid');
      return tracks((await call('song_detail',{ids:ids.join(',')})).songs,20);
    }
    case 'append': {
      const ids=songIds(q.ids), random=songIds(q.random), target=numeric(q.target);
      if(!roomId || !numeric(q.own) || !ids?.length || !random || !target ||
         ids.length>=5000 || ids.includes(target) || !Number.isSafeInteger(q.version) || q.version<1) failed('invalid');
      await call('listentogether_sync_list_command',{roomId,commandType:'REPLACE',userId:q.own,
        version:q.version,displayList:[...ids,target].join(','),randomList:random.join(',')});
      return {};
    }
    case 'meta': {
      const [detail,lyric] = await Promise.allSettled([
        call('song_detail',{ids:q.song}),
        (async()=>{
          let lrc;
          try { lrc = await call('lyric_new',{id:q.song}); } catch {}
          if (!lrc?.lrc?.lyric) lrc = await call('lyric',{id:q.song});
          return lrc;
        })()
      ]);
      const track = detail.value?.songs?.[0] || {};
      const artists = track.ar || track.artists || [];
      return {title:label(track.name),artist:label(artists.map(a=>a.name).join(' / ')),
        duration:Math.max(0,Math.min(86400000,Number(track.dt || track.duration)||0)),
        lrc:String(lyric.value?.lrc?.lyric || '').slice(0,48000),
        trans:String(lyric.value?.tlyric?.lyric || '').slice(0,48000)};
    }
    case 'heartbeat':
      await call('listentogether_heatbeat',{roomId,songId:q.song || '0',playStatus:q.status==='PLAY',progress:q.ms});
      return {};
    case 'control':
      if (!['PLAY','PAUSE','GOTO'].includes(q.command)) failed('invalid');
      await call('listentogether_play_command',{roomId,commandType:q.command,progress:q.ms,
        playStatus:q.command==='PAUSE'?'PAUSE':'PLAY',formerSongId:q.song,targetSongId:q.target,clientSeq:q.seq});
      return {};
    case 'end': await call('listentogether_end',{roomId}); return {};
    default: failed('invalid');
  }
}

async function main() {
  // The SDK logs raw rejected responses. Keep all its diagnostics out of IPC and logs.
  console.log = console.info = console.error = console.warn = console.debug = ()=>{};
  const sdk = require('NeteaseCloudMusicApi');
  const input = createInterface({input:process.stdin,crlfDelay:Infinity});
  for await (const line of input) {
    let reply;
    try { reply = {data:await run(sdk,JSON.parse(line))}; }
    catch (e) {
      const known = ['expired','limited','network','invalid','other_room'];
      reply = {error:known.includes(e?.message) ? e.message : 'network'};
    }
    process.stdout.write(JSON.stringify(reply)+'\n');
  }
}
if (require.main===module) main().catch(()=>process.exit(1));
module.exports = {invitation,playback,run};

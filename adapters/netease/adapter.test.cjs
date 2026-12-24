'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {invitation,playback,run}=require('./adapter.cjs');

const now=1750000000000;
function invite(by='301',time=now,type=23) {
  const nativeUrl='orpheus://listenTogether?roomId=room-1&inviterId='+by;
  return {fromUser:{userId:301},toUser:{userId:202},type,time,
    msg:JSON.stringify({content:{nativeUrl:encodeURIComponent(encodeURIComponent(nativeUrl))}})};
}
test('only in-window, allowlisted native invitations, never forward the message',()=>{
  const parse = (...msgs)=>invitation({data:{msgs}},'301','202',now-2500,now);
  assert.deepEqual(parse(invite()),{room:'room-1',ts:now});
  assert.deepEqual(parse(invite('301',now/1000)),{room:'room-1',ts:now});
  assert.deepEqual(parse(invite('302'),invite('301',now-40000),invite('301',now+60000),
    invite('301',now,1),{...invite(),fromUserId:301,fromUser:{userId:202}},
    {...invite(),toUser:{userId:123}},{...invite(),msg:'not a native invite'}),{});
  assert.deepEqual(parse({type:23,time:now,msg:'["ignore"]'},invite('302'),invite()),{room:'room-1',ts:now});
});
test('only unambiguous native room links for the selected contact are accepted',()=>{
  const message=url=>({...invite(),msg:JSON.stringify({nativeUrl:url})});
  const parse=url=>invitation({msgs:[message(url)]},'301','202',now-10,now);
  const path='listenTogether?roomId=ordinary&inviterId=301';
  for(const wrong of ['https://example.invalid/'+path,'https://music.163.com.example.invalid/'+path,
    'orpheus://'+path+'&roomId=second','orpheus://'+path+'&inviterId=555','orpheus://unrelated?roomId=one'])
    assert.deepEqual(parse(wrong),{});
  assert.deepEqual(parse('https://music.163.com/'+path),{room:'ordinary',ts:now});
});
test('temporary login only yields validated scoped account state',async()=>{
  const key='fixture-key';
  const sdk={login_qr_key:async()=>({body:{code:200,data:{unikey:key}}}),
    login_qr_create:async r=>({body:{code:200,data:{qrimg:'data:image/png;base64,AA=='}}}),
    login_qr_check:async()=>({body:{code:803},cookie:['MUSIC_U=a=b; HttpOnly','tracker=q; Path=/','__csrf=c; Path=/']}),
    user_account:async({cookie})=>{
      assert.deepEqual(cookie,{MUSIC_U:'a=b',__csrf:'c'});
      return {body:{code:200,profile:{userId:202,nickname:'Example'},account:{id:202},phone:'do not copy'}};
    }};
  assert.equal((await run(sdk,{op:'qr'})).key,key);
  assert.deepEqual((await run(sdk,{op:'check',args:{key}})).account,{id:'202',name:'Example'});
  for(const code of [800,801,802]) {
    sdk.login_qr_check=async()=>({body:{code,cookie:'private'}});
    assert.deepEqual(await run(sdk,{op:'check',args:{key}}),{code});
  }
  sdk.login_qr_check=async()=>({body:{code:803},cookie:[]});
  await assert.rejects(run(sdk,{op:'check',args:{key}}),/expired/);
});
test('only list-loop mode can target the actual next song',()=>{
  const data={playlist:{displayList:{result:[11,12,13]},playMode:'ORDER_LOOP'},
    playCommand:{serverSeq:'8',targetSongId:13,playStatus:'PLAY',progress:9500}};
  assert.deepEqual(playback({data}),{next:'11',song:'13',status:'PLAY',ms:9500,seq:8});
  data.playCommand.playStatus=' pause ';
  assert.equal(playback({data}).status,'PAUSE');
  data.playCommand.playStatus='play';
  assert.equal(playback({data}).status,'PLAY');
  data.playlist.playMode='SHUFFLE';
  assert.equal(playback({data}).next,'');
  data.playCommand.targetSongId=44;
  assert.equal(playback({data}).next,'');
});
test('named SDK operations only, no messages or arbitrary requests',async()=>{
  const calls=[];
  const sdk=new Proxy({}, {get(_,k){return async args=>{
    calls.push([k,args]);
    return {body:{code:200,data:{inRoom:true,roomInfo:{roomId:'r1'}}}};
  };}});
  const call=(op,args)=>run(sdk,{op,args,cookie:{MUSIC_U:'test'}});
  assert.deepEqual(await call('status'),{room:'r1'});
  await call('join',{room:'r1',peer:'301'});
  await call('control',{room:'r1',seq:3,song:'55',target:'66',command:'GOTO',ms:0});
  await call('heartbeat',{room:'r1',song:'55',status:'PLAY',ms:42000});
  await assert.rejects(call('send_text',{}),/invalid/);
  assert.deepEqual(calls.map(x=>x[0]),['listentogether_status','listentogether_accept',
    'listentogether_play_command','listentogether_heatbeat']);
  assert.equal(calls[1][1].inviterId,'301');
  assert.equal(calls[2][1].targetSongId,'66');
  assert.equal(calls[3][1].playStatus,true);
});
test('optional installed SDK exposes all operations and locally encodes a QR', {
  skip:!require('node:fs').existsSync(__dirname+'/node_modules/NeteaseCloudMusicApi/main.js')},async()=>{
  const sdk=require('NeteaseCloudMusicApi');
  const names=['login_qr_check','login_qr_key','login_qr_create','user_account','user_follows',
    'msg_private_history','listentogether_status','listentogether_accept','listentogether_sync_playlist_get',
    'cloudsearch','listentogether_sync_list_command','song_detail','lyric_new','lyric','listentogether_heatbeat','listentogether_play_command','listentogether_end'];
  for (const name of names) assert.equal(typeof sdk[name],'function',name);
  const qr=await run({...sdk,login_qr_key:async()=>({body:{code:200,data:{unikey:'local-test-123'}}})},{op:'qr'});
  assert.match(qr.image,/^data:image\/png;base64,iVBOR/);
});

test('song lookup uses the bound account and returns only display metadata',async()=>{
  const cookie={MUSIC_U:'fixture'}, calls=[];
  const songs=[{id:347,name:'测试三',ar:[{name:'组合'}],al:{name:'合辑'},dt:90000,
    url:'private',lyrics:'private',privilege:{id:999}},{id:347,name:'duplicate'},{id:0,name:'invalid'}];
  const sdk={
    cloudsearch:async args=>{calls.push(args);return {body:{code:200,result:{songs}}};},
    song_detail:async args=>{calls.push(args);return {body:{code:200,songs}};}
  };
  const expected=[{id:'347',title:'测试三',artist:'组合',album:'合辑',duration:90000}];
  await assert.rejects(run(sdk,{op:'search',args:{keywords:'三'}}),/expired/);
  assert.deepEqual(await run(sdk,{op:'search',cookie,args:{keywords:' 三 '}}),expected);
  assert.deepEqual(await run(sdk,{op:'details',cookie,args:{ids:['347','346']}}),expected);
  assert.deepEqual(calls,[{keywords:'三',limit:20,offset:0,type:1,cookie},{ids:'347,346',cookie}]);
  await assert.rejects(run(sdk,{op:'details',cookie,args:{ids:['347,346']}}),/invalid/);
  assert.equal(calls.length,2);
  sdk.cloudsearch=async()=>({body:{code:200,result:{songCount:0}}});
  assert.deepEqual(await run(sdk,{op:'search',cookie,args:{keywords:'四'}}),[]);
});

test('room append preserves order and random list, increments our own version only',async()=>{
  const cookie={MUSIC_U:'fixture'}, room={room:'r1',own:'202'}, writes=[];
  const playlist={displayList:{result:[345,346]},randomList:{result:[346,345]},playMode:'ORDER_LOOP',
    version:[{userId:301,version:9},{userId:'202',version:2}]};
  const sdk={
    listentogether_sync_playlist_get:async()=>({body:{code:200,data:{playlist,
      playCommand:{targetSongId:345,playStatus:'PLAY',serverSeq:7}}}}),
    listentogether_sync_list_command:async q=>{writes.push(q);return {body:{code:200}};}
  };
  const read=async()=> (await run(sdk,{op:'playing',cookie,args:room})).queue;
  const queue=await read();
  assert.deepEqual(queue.ids,['345','346']);
  assert.equal(queue.version,2);
  const append=changes=>run(sdk,{op:'append',cookie,args:{...room,target:'347',
    version:queue.version+1,ids:queue.ids,random:queue.random,...changes}});
  for(const changes of [{target:'345'},{ids:['345','bad']},{version:0},{ids:Array(5000).fill('346')}]){
    await assert.rejects(append(changes),/invalid/);
  }
  await append();
  assert.deepEqual(writes,[{cookie,roomId:'r1',userId:'202',commandType:'REPLACE',
    version:3,displayList:'345,346,347',randomList:'346,345'}]);
  playlist.version=[{userId:301,version:9}];
  assert.equal((await read()).version,0);
  playlist.version.push({userId:301,version:10});
  assert.equal((await read()).version,null);
  delete playlist.version;
  assert.equal((await read()).version,null);
  playlist.displayList.result.push('bad-id');
  assert.equal(await read(),null);
});

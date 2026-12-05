const TOUR_I18N = {
  'zh-CN': {
    guide:'引导', replay:'重新查看引导', update:'检查更新', close:'关闭',
    first:'第 1 步（共 3 步）· 先点亮你的 AI 大脑',
    connect:'⚡ 立即连接模型',
    explore:'先逛逛 / 跳过引导', second:'第 2 步 · 初次见面，认识一下',
    questions:['怎么称呼你？','你的日常主业？','眼下最想让我盯的一件事？','喜欢的沟通节奏？'],
    chips:[['Sir','Boss','直呼昵称'],['开发 / AI 工程','学术科研','产品 / 运营','自由职业'],[],['极简结论先行 (3~5行)','条理拆解适度展开','主动提醒漏洞与死线']],
    todo:'例如：周五前交方案（选填，直接记入今日待办）', custom:'自定义', agentName:'管家名字',
    done:'✓ 完成认识 · 写入记忆', skip:'跳过，日常聊着再慢慢熟悉',
    third:'第 3 步 · 技能点按需解锁，随时开聊',
    skills:'基础大脑已就绪！企业微信、邮箱盯盘、飞书与独立副业分身都已封装成可选技能卡——现在不用全配，以后用到哪项再来点亮即可。',
    chat:'🚀 打开桌面窗口，与 {agent_name} 开聊', stay:'留在总览舱',
    protect:'您的所有记忆档案、API Key 与模型配置均独立存储于保护区，升级绝不覆盖。',
    backup:'本地代码将自动备份至 build/backup_* 后升级。', apply:'立即无损更新',
    current:'已是最新版本', applied:'更新已完成', offline:'请通过桌面总览入口打开实时配置舱。', owner:'当前为作者私有母仓，请通过开发流迭代并向公开仓单向导出。'
  },
  en: {
    guide:'Guide', replay:'Replay guide', update:'Check for updates', close:'Close',
    first:'Step 1 of 3 · Ignite Your AI Brain',connect:'⚡ Connect a model',
    explore:'Explore / Skip guide', second:'Step 2 of 3 · Getting acquainted',
    questions:['Preferred Address','Your Role / Focus','Top Priority Todo','Reply Style'],
    chips:[['Sir','Boss','Nickname'],['Software / AI','Research','Product / Operations','Freelance'],[],['Conclusion first (3–5 lines)','Structured detail','Flag risks and deadlines']],
    todo:'Optional · e.g. Submit proposal by Friday', custom:'Custom answer', agentName:'Butler name',
    done:'✓ Save to memory',skip:'Skip and get acquainted later',
    third:'Step 3 of 3 · Unlock skills as you go',
    skills:'Your brain is ready. WeCom, email monitoring, Feishu and independent workers are optional skills. Activate each one when you need it.',
    chat:'🚀 Chat with {agent_name} on desktop',stay:'Stay in overview',
    protect:'Your memory, API keys and model settings are protected during updates.',
    backup:'Local code changes will be backed up to build/backup_* before updating.',apply:'Apply update',
    current:'Already up to date', applied:'Update complete', offline:'Open the live cockpit from the desktop launcher.', owner:'Private author repository. Use the development and public export workflow.'
  }
};
const tourCopy = () => TOUR_I18N[CUR_LANG] || TOUR_I18N['zh-CN'];
let tourStarted = false, tourWaiting = false, tourTimer, tourAnchor, tourStatus = DATA.onboarding, tourRelease;
let tourAgentName = '';
function tourLabels(){
  const t = tourCopy();
  const labels = {
    'tour-guide': uiT('overview.guide') || t.guide,
    'tour-update': t.update,
    tourReplayBtn: uiT('overview.replay_guide') || t.replay
  };
  for (const [id, label] of Object.entries(labels)) {
    const button = document.getElementById(id);
    if (button) button.textContent = label;
  }
}
function tourOverview(ov){
  if(ov.release_integrity) tourRelease=ov.release_integrity;
  if(ov.onboarding) tourStatus=ov.onboarding;
  const vet = !!tourStatus?.veteran;
  const guide = document.getElementById('tour-guide');
  if (guide) guide.hidden = vet;
  if(tourWaiting && ov.any_provider_connected){
    closeCfgModal(); tourIcebreaker(); return;
  }
  if(!tourStarted && !vet && tourStatus?.needs_onboarding) startTour();
}
function dismissTour(){
  tourWaiting=false;clearInterval(tourTimer);tourAnchor=null;
  for(const id of ['tourPane','tourRing','tourOrbit']) document.getElementById(id)?.remove();
}
function tourElement(tag, parent, value='', cls=''){
  const el=document.createElement(tag);el.textContent=value;el.className=cls;parent.appendChild(el);return el;
}
function tourButton(parent,label,action){
  const btn=tourElement('button',parent,label);
  btn.onclick=async()=>{btn.disabled=true;try{await action()}catch(err){showCfgToast(err.message,false)}finally{btn.disabled=false}};
  return btn;
}
function positionTour(){
  if(!tourAnchor)return;
  const rect=tourAnchor.getBoundingClientRect(), ring=document.getElementById('tourRing'), pane=document.getElementById('tourPane');
  if (!ring || !pane) return;
  Object.assign(ring.style,{left:rect.left-4+'px',top:rect.top-4+'px',width:rect.width+8+'px',height:rect.height+8+'px'});
  pane.style.left=Math.max(8,Math.min(innerWidth-pane.offsetWidth-8,rect.right-pane.offsetWidth))+'px';
  pane.style.top=Math.max(8,rect.bottom+pane.offsetHeight+12<innerHeight?rect.bottom+12:rect.top-pane.offsetHeight-12)+'px';
}
window.addEventListener('resize',positionTour);
function spotlight(target,title,body,actions,notice=''){
  dismissTour();tourAnchor=document.querySelector(target);
  tourElement('div',document.body,'','tour-ring').id='tourRing';
  const pane=tourElement('aside',document.body,'','tour-pane');pane.id='tourPane';
  tourElement('h3',pane,title);tourElement('p',pane,body);
  if(notice) tourElement('p',pane,notice,'cfg-account-guide');
  for(const [name,fn] of actions) tourButton(pane,name,fn);
  positionTour();
}
async function tourPost(path,body,next){
  if(!isLive()) throw new Error(tourCopy().offline);
  const res=await apiCall(path,'POST',body);
  if(res.status===401){await ensureUnlockedThen(()=>tourPost(path,body,next));return;}
  if(!res.ok)throw new Error(res.data.error || res.status);
  if(next)next(res.data);
}
function tourNameInput(parent,title,value,onChange){
  const label=tourElement('label',parent,title,'cfg-lbl');
  const field=tourElement('input',label,'','cfg-inp');
  field.maxLength=24;field.dataset.field='agent_name';field.value=value;
  field.placeholder=cockpitAgentName();field.oninput=()=>onChange(field.value);
}
function startTour(){
  tourStarted=true;const t=tourCopy();
  if(tourStatus?.brain_lit ?? DATA.overview.any_provider_connected){tourIcebreaker();return;}
  spotlight('#cfgLaunchBtn',t.first,uiT('accounts.subscription_hint'),[
    [t.connect,async()=>{dismissTour();tourWaiting=true;tourTimer=setInterval(hydrateLiveOverview,3000);await openConfigCenter('providers')}],
    [t.explore,()=>isLive() && tourStatus?.needs_onboarding
      ? (tourAgentName.trim()?tourPost('/api/onboarding/complete',{agent_name:tourAgentName},data=>{
          if(data.agent_name)applyIdentityBrand(data.agent_name);
          dismissTour();
        }):tourPost('/api/onboarding/skip',{},dismissTour)) : dismissTour()]],
    uiT('accounts.network_prerequisite'));
  const firstPane=document.getElementById('tourPane');
  if(DATA.liveServer && !tourStatus?.is_owner_repo && firstPane){
    tourNameInput(firstPane,t.agentName,tourAgentName,value=>tourAgentName=value);
    positionTour();
  }
}
function tourIcebreaker(saved={}){
  dismissTour();const t=tourCopy(), stage=document.getElementById('coreCanvas')?.parentElement;
  if (!stage) return;
  const group=tourElement('div',stage);group.id='tourOrbit';
  const answers={agent_name:tourAgentName,...saved};
  ['address','role','priority_todo','style'].forEach((key,i)=>{
    const bubble=tourElement('details',group,'','orbit');
    const a=[-35,35,145,215][i]*Math.PI/180;
    bubble.style.setProperty('--x',(50+Math.cos(a)*29)+'%');
    bubble.style.setProperty('--y',(50+Math.sin(a)*33)+'%');
    bubble.style.setProperty('--delay',(-1.4*i)+'s');
    const summary=tourElement('summary',bubble,t.questions[i]);
    summary.onclick=e=>{e.preventDefault();bubble.open=true;};
    const choices=tourElement('div',bubble);
    const input=tourElement('input',bubble);
    input.dataset.field=key;input.value=saved[key] || '';
    input.maxLength=[24,80,120,60][i];input.placeholder=i===2?t.todo:t.custom;
    input.setAttribute('aria-label',t.questions[i]);input.oninput=()=>answers[key]=input.value;
    bubble.onpointerenter=e=>{if(e.pointerType==='mouse')bubble.open=true};
    bubble.onpointerleave=()=>{if(!bubble.contains(document.activeElement))bubble.open=false};
    bubble.ontoggle=()=>{if(bubble.open)group.querySelectorAll('details[open]').forEach(el=>{if(el!==bubble)el.open=false})};
    t.chips[i].forEach((label,j)=>tourButton(choices,label,()=>{
      input.value=i===0 && j===2?'':label;answers[key]=input.value;input.focus();
    }));
  });
  const dock=tourElement('div',group,'','tour-dock');tourElement('h3',dock,t.second);
  if(isLive() && !tourStatus?.is_owner_repo){
    tourNameInput(dock,t.agentName,answers.agent_name,value=>answers.agent_name=tourAgentName=value);
    tourButton(dock,t.done,()=>tourPost('/api/onboarding/complete',answers,(data)=>{
      if(data.agent_name)applyIdentityBrand(data.agent_name);
      tourFinish();
    }));
  }
  tourButton(dock,t.skip,()=>!isLive() || tourStatus?.is_owner_repo?tourFinish():tourPost('/api/onboarding/skip',{},tourFinish));
}
function translateTour(){
  tourLabels();
  if(tourAnchor?.id==='cfgLaunchBtn'){startTour();return;}
  if(tourAnchor){tourFinish();return;}
  const group=document.getElementById('tourOrbit');
  if(group?.querySelector('input')){
    const values=Object.fromEntries([...group.querySelectorAll('input')].map(el=>[el.dataset.field,el.value]));
    tourIcebreaker(values);
  }
}
function tourFinish(){
  const t=tourCopy();
  spotlight('[data-node="kit"]',t.third,t.skills,[[fmtX(t.chat,{agent_name:cockpitAgentName()}),()=>tourPost('/api/hud/wake',{},dismissTour)],[t.stay,dismissTour]]);
}
async function showUpdate(){
  const t=tourCopy(), dialog=document.getElementById('releaseDialog');
  if (!dialog) return;
  dialog.replaceChildren();tourElement('h3',dialog,t.update);
  const info=tourElement('p',dialog,'…');
  tourElement('p',dialog,t.protect);
  tourButton(dialog,t.close,()=>dialog.close());dialog.showModal();
  try{
    if(!isLive()){info.textContent=t.offline;return;}
    const res=await apiCall('/api/update/check');
    const data=res.data, badge=data.release_integrity || tourRelease;
    info.textContent=[badge?.[CUR_LANG==='en'?'badge_en':'badge_zh'],data.is_author_private_repo?t.owner:data.remote_short_sha,
      data.remote_message,data.error,(!data.is_author_private_repo && data.ok && !data.update_available)?t.current:'',
      badge?.modified_files?.some(f=>f.endsWith('.py'))?t.backup:''].filter(Boolean).join('\n');
    if(data.update_available)tourButton(dialog,t.apply,async()=>{
      dialog.close();await tourPost('/api/update/apply',{},()=>showCfgToast(t.applied));
    });
  }catch(err){info.textContent=err.message;}
}
tourLabels();

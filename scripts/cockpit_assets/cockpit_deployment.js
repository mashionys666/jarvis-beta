/* A responsibility tree. Runtime events belong to the task activity view. */
const deploymentMap = (() => {
  const t = (cn, en) => CUR_LANG === 'en' ? en : cn;
  let selected = '', shutdown = false, paused = false, expanded = false;
  let index, overview;
  const open=new Set();
  let details=false;
  // Areas are presentation anchors. Inventory, membership and edges come from
  // the same capability declarations used by the host and the other views.
  function anatomy(b) {
    const tree=b.tree||{}, d=tree.deployment||{};
    const tools=Object.values(tree.groups||{}).flat();
    const enabled=tools.filter(tool=>tool.state==='enabled').length;
    const known=tools.length && !tools.some(tool=>tool.state==='unknown');
    const nodes=new Map(), links=[];
    const pause=t('本机暂停','PC paused'), retained=t('留在本机','Saved locally');
    const cloud=t('取决于云端授权','Requires cloud grant');
    const areas={
      core:['Jarvis Core',t('本机认知中枢','Local orchestration')],
      entry:[t('对话与感知','Perception'),t('文字 · 语音 · 截图','Text · Voice · Capture')],
      memory:[t('私人记忆','Memory'),t('偏好与历史','Preferences & history'),retained],
      execution:[t('任务与执行','Execution'),t('日程与独立工坊','Plans · Studio'),t('限已托管提醒','Hosted alerts only')],
      brain:[t('模型接入','Models'),t('订阅 · API · 中转','CLI · API · Relay')],
      skills:[t('技能树','Skills'),known?t(`${enabled} / ${tools.length} 项工具启用`,`${enabled} / ${tools.length} tools enabled`):t('工具状态未知','Unknown availability')],
      channels:[t('通信与云端','Connections'),t('微信 · 飞书 · 托管','Chat · Mail · Cloud'),cloud]
    };
    function add(id,parent,name,purpose,detail='',status='',off=pause){
      const node={id,parent,name,purpose,detail,status,off,children:[],related:[]};
      nodes.set(id,node);
      if(parent)nodes.get(parent).children.push(id);
      return node;
    }
    for(const [id,[name,sub,off]] of Object.entries(areas))add('@'+id,'',name,sub,'','',off);
    // Unfamiliar homes join the first tier without a UI change.
    const target=area=>{
      if(!area)return '@core';
      if(!nodes.has('@'+area))add('@'+area,'',area,t('扩展模块','Extension'));
      return '@'+area;
    };
    const depend=(from,to)=>links.push([from,to,t('依赖','Needs'),t('被依赖','Used by')]);
    const presence=state=>({
      verified:t('上次验证通过','Last check passed'),configured:t('已配置','Configured'),
      degraded:t('上次验证失败','Last check failed'),dormant:t('未配置','Not configured'),
      blocked:t('前置条件未满足','Prerequisite missing')
    })[state]||t('状态未知','Unknown');
    add('@cloud','@channels',t('云端托管','Cloud'),t('中继与离线接管','Relay & standby'),
      t('仅成功托管的提醒、有效的晨报摘要和授权代答可继续。这里的本机配置无法证明服务器当前在线。','Accepted reminders, valid briefings and authorized replies may continue. Local settings do not prove server availability.'),'',cloud);
    const source=t('本机模块','Local component');
    for(const part of b.parts||[]){
      const parent=target(part.area);
      const n=add(part.id,parent,part.title,source,part.description,'',nodes.get(parent).off);
      if(part.contracts)n.contracts=part.contracts;
      for(const id of part.depends_on||[])depend(part.id,id);
    }
    for(const layer of b.memory?.layers||[]){
      add(layer.id,'@memory',layer.title,t('记忆层','Memory layer'),layer.description,'',layer.id==='l0'?pause:retained);
      for(const id of layer.depends_on||[])depend(layer.id,id);
    }
    const steps=b.overview?.steps||[];
    if(steps.length)add('steps','@core',t('会话处理','Conversation'),t('从输入到交付','Input to delivery'),t('按职责展开一次会话，所需步骤随任务而变。','Conversation responsibilities vary by task.'));
    for(const [i,step] of steps.entries()){
      const key='step-'+step.id;
      add(key,'steps',step.title,t(`环节 ${i+1}`,`Stage ${i+1}`),step.description);
      links.push([key,step.target_id,t('所属模块','Handled by'),t('会话环节','Stage')]);
    }
    for(const input of tree.controls||[]){
      const key='input-'+input.id;
      add(key,'@entry',input.label,t('桌面工具','Desktop control'),input.description);
      for(const act of input.actions||[]){
        add(key+'-'+act.id,key,act.label,act.shortcut,act.hint===act.label?input.description:act.hint,act.shortcut);
      }
    }
    if(nodes.has('brain'))for(const [i,route] of (d.routes||[]).entries()){
      const state=route.primary?t('已配主路由','Primary set'):t('主路由未接入','No primary');
      add('route-'+i,'brain',route.title,state,t('按本机顺序选择可用模型。备用通道还受权限和费用设置限制。','Local model selection respects order, permission and budget.'),t(`${state} · ${route.backups} 个备选`,`${state} · ${route.backups} backups`));
    }
    const toolState={unknown:t('权限状态未知','Policy unavailable'),enabled:t('已启用','Enabled'),inactive:t('未启用','Inactive'),restricted:t('受限','Restricted')};
    for(const [label,keys] of bpDomains(tree.groups?tree:{groups:{}})){
      const rows=keys.flatMap(k=>tree.groups?.[k]||[]);
      if(!rows.length)continue;
      const parent='domain-'+keys[0], count=rows.filter(row=>row.state==='enabled').length;
      add(parent,'@skills',label,t(`${rows.length} 项工具`,`${rows.length} tools`),t('选择一项工具，查看职责、操作类型和可用条件。','Select a tool to inspect its purpose, operations and availability.'),rows.some(row=>row.state==='unknown')?toolState.unknown:t(`${count} / ${rows.length} 启用`,`${count} / ${rows.length} enabled`));
      for(const row of rows) {
        const n=add('tool-'+row.id,parent,row.label,t(`${row.actions} 项操作`,`${row.actions} actions`),row.purpose,toolState[row.state]);
        n.effects=row.effects;
      }
    }
    for(const svc of tree.services||[]){
      const key='svc-'+svc.id;
      const parent=target(svc.area);
      const label=t('已注册服务','Service');
      add(key,parent,svc.label,label,svc.description,presence(d.services?.[svc.id]),svc.area==='cloud'?cloud:pause);
      for(const id of svc.depends_on||[])depend(key,'svc-'+id);
      for(const id of svc.exposed_tools||[])links.push([key,'tool-'+id,t('提供工具','Exposes'),t('来自服务','Service')]);
    }
    // Cross-links never participate in the ownership traversal, including cycles.
    for(const [a,b,forward,back] of links){
      if(!nodes.has(a)||!nodes.has(b))continue;
      nodes.get(a).related.push([b,forward]);
      nodes.get(b).related.push([a,back]);
    }
    const skills=nodes.get('@skills');
    skills.detail=t('工具按用途分组。点进一项，可以看到它能做什么、哪些操作需要确认，以及由哪个服务提供。','Browse tools by purpose, permission and service provider.');
    skills.status=t(`注册服务 ${tree.services?.length||0} 项　工具 ${tools.length} 项`,`${tree.services?.length||0} services · ${tools.length} tools`);
    for(const n of nodes.values()){
      if(n.children.length&&!n.detail)n.detail=n.children.map(k=>nodes.get(k).name).join('  ·  ');
    }
    return nodes;
  }
  const icon = shape => `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${shape}"/></svg>`;
  function controls(){
    const toggle=bpElement('bpShutdown');
    toggle.textContent=t('关机推演','PC off');
    toggle.setAttribute('aria-checked',String(shutdown));
    const motion=bpElement('bpMotion');
    const quiet=window.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches;
    motion.disabled=Boolean(quiet);
    motion.title=quiet?t('系统已减少动态效果','Reduced motion enabled'):paused?t('继续动画','Play'):t('暂停动画','Pause');
    motion.setAttribute('aria-label',motion.title);
    motion.innerHTML=icon(paused||quiet?'M7 4l12 8-12 8z':'M8 5v14M16 5v14');
    const full=bpElement('bpImmersive');
    full.title=expanded?t('退出沉浸模式','Exit immersive view'):t('沉浸模式','Immersive view');
    full.setAttribute('aria-label',full.title);
    full.innerHTML=icon(expanded?'M4 9h5V4M20 9h-5V4M4 15h5v5M20 15h-5v5':'M9 4H4v5M15 4h5v5M4 15v5h5M20 15v5h-5');
    bpElement('bpPanelTopology').classList.toggle('dm-max',expanded);
  }
  const marks={
    '@entry':'M3 7V4h4M17 4h4v3M21 17v3h-4M7 20H3v-3M5 12h2l2-4 3 9 3-10 2 5h2',
    '@memory':'M2 8l10-5 10 5-10 5zM3 12l9 5 9-5M3 16l9 5 9-5',
    '@brain':'M10 4H5v5h5zM19 15h-5v5h5zM14 6h5v5M10 18H5v-5M9 15l6-6',
    '@execution':'M20 8a9 9 0 1 0 0 8M10 8l6 4-6 4zM18 12h4',
    '@channels':'M9 13a4 4 0 0 0 6 0l5-5a4 4 0 0 0-6-6l-3 3M15 11a4 4 0 0 0-6 0l-5 5a4 4 0 0 0 6 6l3-3',
    '@skills':'M10 3h4v4h-4zM4 17h4v4H4zM16 17h4v4h-4zM12 7v5M6 17v-5h12v5'
  };
  function nodeButton(n){
    const {id,name,purpose,children,off}=n;
    const attr=`type="button" data-bp-action="node" data-bp-id="${esc(id)}"`;
    const sub=!n.parent||!n.status||purpose===n.status ? purpose :
      id.startsWith('tool-') ? purpose+' · '+n.status : n.status;
    const label=`<span class="dm-copy"><b>${esc(name)}</b><small>${esc(sub)}</small><small class="dm-off">${esc(off)}</small></span>`;
    const plus=children.length?'<i class="dm-more" aria-hidden="true"></i>':'';
    if(id==='@core')return `<button class="dm-sun" ${attr} aria-label="Jarvis Core">
      <canvas class="dm-sky" aria-hidden="true"></canvas><span class="dm-caption">${label}${plus}</span></button>`;
    const head=!n.parent;
    const title=[name,sub].filter(Boolean).join(' · ');
    const glyph=head?icon(marks[id]||'M12 2l10 10-10 10L2 12zM12 8v8M8 12h8'):'';
    return `<button class="${head?'dm-point dm-head':'dm-child'}" ${attr} hidden title="${esc(title)}">
      <span class="dm-mark" aria-hidden="true">${glyph}</span>${label}${plus}</button>`;
  }
  function plot(){
    const nodes=[...index.values()];
    const wires=nodes.filter(n=>n.id!=='@core').map(n=>
      `<path data-link="${esc(n.id)}" vector-effect="non-scaling-stroke" opacity="0"/>`).join('');
    const nav=(action,id,cn,en,content)=>`<button type="button" data-bp-action="${action}" data-bp-id="${id}"
      aria-label="${t(cn,en)}" title="${t(cn,en)}">${content}</button>`;
    return `<div class="dm-universe"><div class="dm-world">
      <svg class="dm-links" width="1" height="1" aria-hidden="true">${wires}</svg>
      ${nodes.map(nodeButton).join('')}</div>
      <div class="dm-dock">
        ${nav('node','home','收起全部','Collapse all',icon('M4 11l8-7 8 7v9h-6v-6h-4v6H4z'))}
        ${nav('fit','','适应画布','Fit to view',icon('M4 9V4h5M15 4h5v5M20 15v5h-5M9 20H4v-5M9 12h6M12 9v6'))}
        <i></i>${nav('zoom','-','缩小','Zoom out',icon('M5 12h14'))}<span class="dm-scale"></span>
        ${nav('zoom','+','放大','Zoom in',icon('M5 12h14M12 5v14'))}
      </div>
      <span class="dm-hint">${t('拖动画布　滚轮缩放　点击节点展开','Drag to pan　Scroll to zoom　Select to expand')}</span>
    </div>`;
  }
  function inspect(){
    const panel=bpElement('archInspectorBar'),n=index.get(selected);
    panel.hidden=!n || !details;
    if(panel.hidden){panel.innerHTML='';return;}
    const related=n.related.map(([id,label])=>`<button type="button" data-bp-action="node" data-bp-id="${esc(id)}"><small>${esc(label)}</small> ${esc(index.get(id).name)} <span>↗</span></button>`);
    const effects=n.effects?[[t('只读','Read'),n.effects.read],[t('写入','Write'),n.effects.write],[t('需确认','Confirm'),n.effects.confirm]]
      .filter(([,count])=>count).map(([label,count])=>`${label} ${count}`).join('　'):'';
    panel.innerHTML=`<div class="dm-detail">
      <button type="button" class="dm-close" data-bp-action="hide-detail" aria-label="${t('关闭说明','Close details')}">${icon('M6 6l12 12M6 18L18 6')}</button>
      <small>${esc(index.get(n.parent||'@core').name)}　/　${shutdown?t('关机推演','PC off'):t('能力说明','Details')}</small>
      <h3>${esc(n.name)}</h3>
      ${n.status&&!shutdown?`<strong>${esc(n.status)}</strong>`:''}
      <p>${esc(n.detail)}</p>
      ${effects?`<strong>${effects}</strong>`:''}
      ${n.contracts?`<section><h4>${t('输入','Input')}</h4>${esc(n.contracts.inputs)}<h4>${t('输出','Output')}</h4>${esc(n.contracts.outputs)}</section>`:''}
      ${shutdown?`<strong>${esc(n.off)}</strong>`:''}
      ${related.length?`<section><h4>${t('关联能力','Connected to')}</h4>${related.join('')}</section>`:''}
    </div>`;
    panel.scrollTop=0;
  }
  function sync(){
    inspect();
    const stage=bpElement('dmPlot');
    stage.classList.toggle('dm-offline',shutdown);
    neuralScene.refresh({index,selected,open,paused});
  }
  function render(){
    if(!blueprintDeveloper())return;
    index=anatomy(bpData());
    for(const key of open)if(!index.get(key)?.children.length)open.delete(key);
    if(!index.has(selected))selected='';
    controls();
    const stage=bpElement('dmPlot'),html=plot();
    if(overview!==html){
      stage.innerHTML=overview=html;
      neuralScene.mount(stage.querySelector('.dm-universe'),index);
    }
    sync();
  }
  function collapse(id){
    open.delete(id);
    for(const child of index.get(id).children)if(open.has(child))collapse(child);
  }
  function select(id,toggle=false) {
    if(id==='home'){
      selected='';open.clear();details=false;
      neuralScene.home();
    }else{
      const node=index?.get(id);
      if(!node)return;
      for(let p=node.parent;p;p=index.get(p).parent)open.add(p);
      const closing=toggle&&open.has(id);
      if(closing)collapse(id);
      else if(node.children.length)open.add(id);
      selected=id;
      details=!closing&&(!node.children.length||!!node.contracts||!!node.related.length||id==='@cloud');
    }
    sync();
  }
  function act(action,id){
    switch(action) {
      case 'fit':neuralScene.refresh(null,true);break;
      case 'zoom':neuralScene.zoom(id==='+'?1.2:1/1.2);break;
      case 'hide-detail':details=false;sync();break;
      case 'node':select(id,true);break;
      case 'shutdown':shutdown=!shutdown;controls();sync();break;
      case 'motion':paused=!paused;controls();sync();break;
      case 'immerse':expanded=!expanded;controls();break;
    }
  }
  function leave(){
    neuralScene.stop();
    expanded=false;
    bpElement('bpPanelTopology').classList.remove('dm-max');
    overview=null;
    bpElement('dmPlot').innerHTML='';
    bpElement('archInspectorBar').innerHTML='';
  }
  function reset(){
    leave();
    selected='';open.clear();shutdown=details=false;index=null;
    bpElement('bpShutdown').setAttribute('aria-checked','false');
  }
  function dismiss(){
    if(!bpDeployment||blueprintState.tab!=='topology')return false;
    if(details)act('hide-detail');
    else if(open.size){
      let id=selected;
      while(id&&!open.has(id))id=index.get(id).parent;
      select(id||[...open].pop(),true);
    }
    else if(expanded)act('immerse');
    else return false;
    return true;
  }
  return {render,reset,leave,dismiss,act,locate:select};
})();

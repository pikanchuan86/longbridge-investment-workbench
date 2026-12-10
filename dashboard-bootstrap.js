/* Only an offline file may load the private embedded snapshot. HTTP uses same-origin JSON. */
(async function(){
  function script(src,optional=false){
    return new Promise((resolve,reject)=>{
      const node=document.createElement('script');node.src=src;node.onload=resolve;
      node.onerror=()=>optional?resolve():reject(Error('无法加载 '+src));document.head.appendChild(node);
    });
  }
  try{
    if(location.protocol==='file:')await script('data/embedded.js',true);
    await script('dashboard.js');await script('dashboard-v4.js');await script('dashboard-pro.js',true);await script('dashboard-advisor.js',true);
  }catch(e){const notice=document.getElementById('notice');notice.style.display='block';notice.textContent=e.message;}
})();

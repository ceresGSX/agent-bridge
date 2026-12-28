/** 页面看得见时才更新：切到后台就停掉计时器，一个请求都不发；回到前台马上更新一次。 */
export function pollWhileVisible(onShow, onTick, every) {
  let timer;
  const sync = () => {
    clearInterval(timer);
    if (document.hidden) return;
    onShow();
    timer = setInterval(onTick, every);
  };
  document.addEventListener("visibilitychange", sync);
  sync();
}

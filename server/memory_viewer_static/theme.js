'use strict';

// 迁移页与主查看器可能分属不同端口（origin 不同，localStorage 互不可见）：
// 主题取值依次为 URL 显式携带的 ?theme=（跨端口启动时由调用方传递）、
// 本源已保存的选择，默认亮色。
const themeParam = new URLSearchParams(location.search).get('theme');
document.documentElement.dataset.theme = ['dark', 'light'].includes(themeParam)
  ? themeParam
  : localStorage.getItem('ogmemory-viewer-theme') === 'dark' ? 'dark' : 'light';

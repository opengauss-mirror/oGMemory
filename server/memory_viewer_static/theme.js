'use strict';

// 迁移页在渲染前应用主查看器保存的主题，避免暗色查看器跳转后闪回系统亮色。
document.documentElement.dataset.theme = localStorage.getItem('ogmemory-viewer-theme') === 'dark' ? 'dark' : 'light';

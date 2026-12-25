import { defineConfig } from 'vite';

// 相对路径：同一份构建产物既能挂在根域名，也能挂在 GitHub Pages 的 /<仓库>/ 子路径下。
export default defineConfig({
  base: './',
});

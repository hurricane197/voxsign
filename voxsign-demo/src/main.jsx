import React from 'react';
import ReactDOM from 'react-dom/client';
import { Toaster } from 'sonner';
import Index from './pages/Index';
import './index.css';

ReactDOM.createRoot(document.getElementById('root')).render(
  <React.StrictMode>
    <Index />
    <Toaster position="top-center" theme="dark" richColors closeButton />
  </React.StrictMode>,
);

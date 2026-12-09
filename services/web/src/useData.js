// src/useData.js - load data for a page; while it reloads (period change) the old data stays on screen
import { useEffect, useState } from 'react';

export default function useData(loader, deps) {
  const [state, setState] = useState({ data: null, error: null, loading: true });
  useEffect(() => {
    let cancelled = false;                     // ignore a slow answer after the user changed the filter
    setState(prev => ({ ...prev, loading: true }));
    loader()
      .then(data => { if (!cancelled) setState({ data, error: null, loading: false }); })
      .catch(error => { if (!cancelled) setState(prev => ({ ...prev, error, loading: false })); });
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);
  return state;
}

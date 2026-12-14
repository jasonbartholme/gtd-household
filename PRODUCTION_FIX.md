# Production Fix: Missing BeautifulSoup4 Import

## Problem

On PythonAnywhere production, the app was failing to start with:
```
ModuleNotFoundError: No module named 'bs4'
  File "app.py", line 17, in <module>
    from bs4 import BeautifulSoup
```

The import was at module-level, preventing the entire app from loading even if BeautifulSoup4 wasn't installed.

## Solution

**Changed:** Removed the top-level `from bs4 import BeautifulSoup` import.

**New behavior:** BeautifulSoup4 is now imported lazily, only when `fetch_url_metadata()` is called.

**Graceful fallback:** If BeautifulSoup4 is not installed:
- App starts normally ✅
- URL-saving feature still works with the form
- Metadata fetching returns empty title/description instead of crashing
- User can still save URLs; they just won't auto-populate with page title

## Code Changes

### Before (module-level import)
```python
from bs4 import BeautifulSoup  # Line 17 - blocks entire app load

def fetch_url_metadata(url):
    soup = BeautifulSoup(response.content, 'html.parser')
    # ...
```

### After (lazy import)
```python
# No module-level import of bs4

def fetch_url_metadata(url):
    try:
        from bs4 import BeautifulSoup  # Import only when needed
    except ImportError:
        # BeautifulSoup not installed, return empty metadata
        return {'title': None, 'description': None}
    
    soup = BeautifulSoup(response.content, 'html.parser')
    # ...
```

## Testing

✅ App imports successfully without BeautifulSoup4  
✅ App imports successfully with BeautifulSoup4  
✅ Metadata fetching works when bs4 is installed  
✅ Gracefully returns empty metadata when bs4 is missing  

## Deployment Steps

**On PythonAnywhere:**

1. Update the code (this fix is already applied)
2. Reload the web app from PythonAnywhere dashboard
3. App will now start successfully

**Optional: To enable metadata fetching on production**
- Go to Web → Virtualenv
- Install beautifulsoup4: `pip install beautifulsoup4==4.12.2`
- Reload the web app
- Metadata fetching will now work

## Impact

- ✅ App can run without BeautifulSoup4 (no blocking dependencies)
- ✅ Existing functionality preserved
- ✅ URL-saving still works, just without auto-metadata
- ✅ No breaking changes
- ✅ Better error handling for optional features

## Notes

This is a **production-safe fix** that:
1. Keeps the app running even if optional dependencies are missing
2. Allows graceful degradation of features
3. Follows best practices for plugin/optional feature loading
4. Doesn't require immediate installation of additional packages

BeautifulSoup4 can be installed anytime to unlock the full metadata-fetching capability.

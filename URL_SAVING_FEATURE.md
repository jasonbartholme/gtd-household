# Save URL to Task Feature

This feature allows users to quickly save URLs from their mobile browser as task items in the household GTD app.

## How It Works

### 1. **iOS/Android Share Sheet Integration**

Users can configure their mobile device's share sheet to send URLs to your GTD app:

#### iOS Setup:
1. On the iOS home screen, long-press the app icon
2. Select "Edit Actions" (or similar)
3. Add a share sheet action pointing to: `https://your-app-url/save-url?url=%@`

#### Android Setup:
1. Navigate to Settings > Default Apps > Browser
2. Set the custom action URL in your launcher/shortcut app to: `https://your-app-url/save-url?url=%s`

### 2. **Using the Feature**

**On mobile:**
1. Find a webpage you want to save as a task
2. Tap the Share button
3. Select your GTD app from the share sheet
4. The page title and meta description are automatically fetched

**In the GTD app:**
1. A modal appears with:
   - **URL Preview** - The full URL is displayed
   - **Page Metadata** - Automatically fetched title and description
   - **Task Title** - Pre-filled with page title (editable)
   - **Description** - Pre-filled with meta description (editable)
   - **Project** - Optional project selection (leaves in Inbox if not selected)

2. Click "Save Task" to create the task
3. If a project is selected, the task is marked as "ready"; otherwise it goes to "icebox"
4. The modal closes automatically on success

### 3. **Viewing Saved URLs**

URLs are displayed as clickable links in several views:

- **Task Edit/Detail** - Shows a formatted card with the URL and title
- **Project Detail** - Inline URL links with 🔗 icon
- **Calendar View** - URL links in event details
- **Archive** - URLs shown in archived task details

The URL is displayed with:
- **Icon**: 🔗 for easy identification
- **Link Title**: The page title if available, otherwise the URL itself
- **Full URL**: Shown below the title for reference
- **Style**: Uses the app's dark theme with info color (blue)

## Technical Details

### Database Changes

Added two new fields to the `ActionItem` model:
- `url` - VARCHAR(2048) - Stores the full URL
- `url_title` - VARCHAR(500) - Stores the page title for display

### API Endpoints

#### GET `/save-url`
- **Parameters**: 
  - `url` (string, required) - The URL to save
- **Description**: Landing page that accepts a URL parameter, fetches metadata, and displays a save form
- **Response**: HTML form in a modal-style page

#### POST `/action/add-from-url`
- **Content-Type**: application/json
- **Body**:
  ```json
  {
    "url": "https://example.com",
    "title": "Task Title",
    "description": "Optional task description",
    "url_title": "Page Title (optional)",
    "project_id": null
  }
  ```
- **Response**: JSON with success status and action ID
- **Status Codes**:
  - `201 Created` - Task successfully created
  - `400 Bad Request` - Invalid URL or missing title
  - `401 Unauthorized` - Not authenticated

### Metadata Fetching

The `fetch_url_metadata()` function:
1. Fetches the page content with a timeout of 5 seconds
2. Extracts the page title from:
   - `<title>` tag (highest priority)
   - `og:title` meta property
3. Extracts description from:
   - `meta[name="description"]` tag (highest priority)
   - `og:description` meta property
4. Gracefully handles network errors and returns empty metadata if fetch fails

### Security & Validation

- URLs are validated and normalized (adds `https://` if no scheme)
- URL length is limited to 2,048 characters
- URLs are stored as plain text (clickable links)
- Task creation requires authentication (via Flask session)
- Project access is validated (must belong to user's household)

## UI/UX Features

### Save URL Page (`templates/save_url.html`)

- **Responsive Design** - Mobile-first (works great on phones)
- **Dark Theme** - Matches the main app styling
- **Gradient Header** - Purple gradient for visual appeal
- **Empty State** - Shows helpful message if no URL provided
- **Loading State** - Shows spinner during form submission
- **Auto-close** - Modal closes automatically after successful save
- **Form Validation** - Title is required, URL length checked

### URL Display in Tasks

- Clickable with `target="_blank"` to open in new tab
- Styled as links with info color (#667eea or similar blue)
- Word-break handling for long URLs
- Icon indicator (🔗) for easy scanning

## Usage Examples

### Browser Bookmarklet (Alternative)

If share sheet integration isn't available, users can use a bookmarklet:

```javascript
javascript:window.open('https://your-app-url/save-url?url='+encodeURIComponent(window.location.href)+'&title='+encodeURIComponent(document.title))
```

Paste this into your browser's bookmark URL field. When clicked, it opens the save dialog in a new window.

### Direct URL Access

You can also manually navigate to the save-url page:
- `https://your-app-url/save-url?url=https://example.com`
- `https://your-app-url/save-url` (empty state - shows helpful message)

## Project Assignment

When saving a URL to a specific project:
- The task is automatically set to "ready" status
- It's placed in the project's default phase
- The sort order is automatically calculated
- Collaborators (if any) are notified via push notification

If no project is selected:
- The task goes to "icebox" status
- It appears in the user's inbox view
- No automatic phase assignment

## Future Enhancements

Possible improvements:
1. **Custom URL Title** - Allow users to rename the page title before save
2. **URL Preview** - Show a screenshot or favicon of the page
3. **Duplicate Detection** - Warn if URL is already saved
4. **URL Tagging** - Auto-tag based on domain (e.g., "github", "docs")
5. **Bulk Import** - Save multiple URLs at once
6. **URL Clipboard** - Quick action to copy URL to clipboard from task view

## Troubleshooting

### Metadata not fetching
- Some websites block requests from automated clients
- The fallback gracefully handles this - just the URL is saved
- Users can manually edit the task title/description

### Share sheet not appearing
- Ensure your app URL is in the user's approved share targets
- Try configuring in browser settings or launcher app
- Bookmarklet provides a reliable alternative

### URL not clickable
- Check that the URL has a valid scheme (http:// or https://)
- Manually navigate to the task edit page and verify the URL is stored

## Development Notes

### Testing the Feature

```bash
# Start the Flask app
python app.py

# Test the endpoint directly
curl "http://localhost:5000/save-url?url=https://github.com"

# Test API endpoint
curl -X POST http://localhost:5000/action/add-from-url \
  -H "Content-Type: application/json" \
  -d '{
    "url": "https://example.com",
    "title": "My Test Task",
    "project_id": null
  }'
```

### Database Migration

The new columns are created automatically via SQLAlchemy when `db.create_all()` is called. No manual migration needed.

For existing databases, the columns are added lazily on first access.

## Standards & Best Practices

- **URL Validation**: Uses `urllib.parse.urlparse` from Python stdlib
- **HTML Parsing**: Uses `BeautifulSoup` for robust HTML parsing
- **Error Handling**: Graceful degradation - missing metadata doesn't prevent save
- **Security**: Input validation, session-based auth, SQL parameterized queries
- **Accessibility**: Form labels, semantic HTML, keyboard navigation
- **Mobile First**: Responsive design, touch-friendly buttons, optimized for small screens

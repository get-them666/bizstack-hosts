# Broom Service - Turnover Cleaning Calculator

## Implementation Summary

### File Modified
- **`/Users/shaunoleary/bizstack-hosts/templates/index.html`**

### Features Implemented

#### 1. Interactive Pricing Calculator (Lines 430-540)
Located in the Pricing section after the three service tier cards.

**Input Fields:**
- **Bedrooms dropdown**: Studio/0, 1, 2, 3, 4, 5+ 
- **Bathrooms dropdown**: 1, 2, 3, 4, 5+
- **Square footage**: Optional number input
- **Add-on checkboxes**:
  - Inside Oven (+$35)
  - Inside Refrigerator (+$30)
  - Inside Microwave (+$20)
  - Interior Windows (+$50)
  - Deep Clean (+30%)
  - Move-Out Clean (+20%)

**Real-Time Calculation:**
- Base rate formula: `$80 + ($20 × bedrooms) + ($30 × bathrooms)`
- Flat add-ons: Sum of selected checkbox fees
- Percentage add-ons: Applied to subtotal (Deep Clean 30%, Move-Out 20%)
- Display breakdown: Base rate, Flat add-ons, Subtotal, Percentage add-ons (if any), Total

**UI/UX:**
- Two-column layout on desktop (inputs left, quote card right)
- Stacks vertically on mobile
- Dark gradient quote card (slate-900 to slate-800) with white text
- Indigo accent colors matching site theme
- Rounded corners (rounded-3xl) matching existing service cards
- Hover effects on add-on checkboxes (border highlight when selected)
- Responsive grid: `lg:grid-cols-5` with `lg:col-span-3` for inputs, `lg:col-span-2` for quote

#### 2. Booking Modal (Lines 694-747)
Triggered by "Book This Clean →" button below the total.

**Features:**
- Full-screen overlay with backdrop blur
- Pre-filled quote summary in indigo card showing:
  - Bedroom/bathroom count
  - Square footage (if provided)
  - Base rate, add-ons, percentage adjustments
  - Total amount
- Form fields (matching existing `/book` route):
  - Full name (required)
  - Phone (required)
  - Email (required)
  - Date (required, defaults to tomorrow)
  - Time (required)
  - Property address (optional)
- Hidden fields:
  - `service_type`: Auto-set to "Deep Cleaning" if Deep Clean add-on selected, otherwise "Turnover Cleaning"
  - `amount`: Calculator's computed total
  - `calc_details`: JSON string with full breakdown (for future server use)
- Close mechanisms:
  - X button (top-right)
  - Backdrop click
  - Escape key
- Body scroll lock when modal is open

#### 3. Cross-Sell Link (Lines 536-539)
Below the calculator:

> Need renovations before listing? Visit our sister company [BuildStack Construction →](https://construction.bizstackperks.com)

- Centered, subtle text (text-slate-500)
- Indigo link with hover effect
- Opens in new tab with `rel="noopener"`

#### 4. JavaScript Logic (Lines 863-972)
Vanilla JS, no frameworks. Wrapped in IIFE to avoid global scope pollution.

**Key Functions:**
- `recalc()`: Recalculates quote on any input change
- `openModal()`: Opens booking modal with pre-filled details
- `closeModal()`: Closes modal and restores body scroll
- `fmt(n)`: Formats numbers as currency ($1,234)
- `bedLabel(v)` / `bathLabel(v)`: Converts dropdown values to display labels

**Event Listeners:**
- All `.calc-input` elements trigger `recalc()` on input/change
- Add-on checkboxes toggle visual highlight (border + background)
- "Book This Clean" button opens modal
- Modal close button, backdrop, and Escape key close modal

**State Management:**
- Current quote stored in `calc.dataset.currentQuote` as JSON
- Modal reads this data to populate summary and hidden fields

### Styling
- Uses Tailwind CSS classes matching existing site patterns
- No new CSS classes added (all utility classes)
- Mobile-responsive: inputs stack on small screens via `grid-cols-1 lg:grid-cols-5`
- Accessibility: `role="dialog"`, `aria-modal="true"`, `aria-labelledby`, close button with `aria-label`

### Integration Notes
- **Server Route**: Modal POSTs to existing `/book` endpoint (main.py:2532)
- **Field Compatibility**: All form field names match the server's `Form(...)` parameters
- **Pricing**: Calculator shows a quote; server uses its own pricing logic (Turnover Cleaning $160, Deep Cleaning $275, etc.)
- **Future Enhancement**: The `calc_details` hidden field contains the full breakdown and could be used by the server to implement custom pricing if needed

### Testing Checklist
- [ ] Load index.html in browser
- [ ] Verify calculator renders in Pricing section
- [ ] Change bedrooms/bathrooms → total updates instantly
- [ ] Check/uncheck add-ons → flat fees and percentages calculate correctly
- [ ] Enter square footage → no effect on price (optional field)
- [ ] Click "Book This Clean" → modal opens with pre-filled summary
- [ ] Fill form and submit → redirects to /book confirmation page
- [ ] Close modal via X, backdrop click, or Escape key
- [ ] Test on mobile viewport → inputs stack vertically
- [ ] Verify cross-sell link opens BuildStack Construction in new tab

# Absolute Batman eBay deal scanner

Every 15 minutes this checks eBay for Absolute Batman listings and sends an alert to your phone when one is at or below half of market value:

- **Buy It Now** (and Best Offer) listings where price + shipping is 50% of market or less
- **Auctions ending in the next 6 hours** where the current bid + shipping is still 50% of market or less

It only alerts when you'd save at least $20, and it never alerts about the same listing twice.

Market values come from the **Absolute Batman Comps** Google Sheet (or `comps.csv` in this repo if the sheet isn't linked). Each row is one issue + cover + grade. The scanner only alerts on books that match a row, so to start tracking a new issue or variant, add a row.

## Comp sheet columns

| Column | What it does |
|---|---|
| Issue | Issue number |
| Cover | `Cover A` for the main cover. Cover A rows skip any listing that mentions variant, virgin, foil, 1:25, sketch, an artist's variant name, etc. |
| Grade | `Raw` or a CGC/CBCS grade like `9.8` |
| Market value ($) | What the book actually sells for |
| Title must include | Words that all have to be in the listing title (comma separated), e.g. `gerads` |
| Title must exclude | Words that rule a listing out, e.g. `nycc, sketch` |

The scanner always skips reprints, 2nd/3rd prints, Noir editions, lots/sets/runs, "you pick" listings, PGX slabs and trades.

## Setup

1. **eBay keys.** At developer.ebay.com, go to Application Keys and create a **Production** keyset. When eBay asks about marketplace account deletion notifications, choose the exemption (this app stores no eBay user data). Copy the **App ID (Client ID)** and **Cert ID (Client Secret)**.
2. **ntfy.** Install the ntfy app on your phone and subscribe to your private topic name.
3. **Repo secrets.** In this GitHub repo: Settings > Secrets and variables > Actions > New repository secret. Add:
   - `EBAY_CLIENT_ID`
   - `EBAY_CLIENT_SECRET`
   - `NTFY_TOPIC`
4. **Link the Google Sheet (optional but recommended).** In the sheet: File > Share > Publish to web > choose the `Comps` tab and `Comma-separated values (.csv)` > Publish. Copy the link. In GitHub: Settings > Secrets and variables > Actions > **Variables** tab > New repository variable named `COMPS_CSV_URL` with that link.
5. **Test it.** Actions tab > "Scan eBay for Absolute Batman deals" > Run workflow. Open the run to see how many listings it checked and why others were skipped.

## Changing the rules

Add any of these under Settings > Secrets and variables > Actions > **Variables**:

| Variable | Default | Meaning |
|---|---|---|
| `DEAL_RATIO` | `0.5` | Alert at or below this fraction of market value (0.6 = 60%) |
| `MIN_SAVINGS` | `20` | Minimum dollars below market value |
| `MAX_PRICE` | none | Skip anything costing more than this |
| `AUCTION_HOURS` | `6` | How soon an auction has to end before you hear about it |

## Notes

- **Repo visibility.** A public repo gets unlimited free GitHub Actions minutes. Your keys stay hidden either way because they're stored as secrets. A private repo gets 2,000 free minutes a month, which isn't enough for every 15 minutes; if you keep it private, change the cron line in `.github/workflows/scan.yml` to `*/30 * * * *`.
- GitHub sometimes runs scheduled jobs a few minutes late.
- Auction alerts show the bid at the time of the scan. Bids usually jump in the last minutes, so treat the alert as "worth watching," not a guaranteed price.
- Always check the photos before buying. A mislabeled variant or reprint can slip past the filters.

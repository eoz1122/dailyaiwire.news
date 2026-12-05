import json
import os
import logging
from datetime import datetime, timezone

import db
from services.ai_costs import estimate_gemini_cost, estimate_logged_ai_cost

logger = logging.getLogger('budget')

class BudgetTracker:
    """Track Gemini API usage and enforce monthly budget caps"""

    def __init__(
        self,
        budget_file="budget_tracker.json",
        monthly_cap_usd=None,
        daily_cap_usd=None,
    ):
        self.budget_file = budget_file
        self.monthly_cap = float(
            monthly_cap_usd
            if monthly_cap_usd is not None
            else os.getenv("MONTHLY_BUDGET_USD", "10.0")
        )
        self.daily_cap = float(
            daily_cap_usd
            if daily_cap_usd is not None
            else os.getenv("DAILY_BUDGET_USD", "1.50")
        )
        self.load_usage()
    
    def load_usage(self):
        """Load usage data from file"""
        if os.path.exists(self.budget_file):
            with open(self.budget_file, 'r') as f:
                self.data = json.load(f)
                # Migration: Ensure breakdown exists
                if "breakdown" not in self.data:
                    self.data["breakdown"] = {}
        else:
            self.data = {
                "current_month": datetime.now().strftime("%Y-%m"),
                "total_spent": 0.0,
                "requests": 0,
                "tokens_used": 0,
                "breakdown": {}
            }
    
    def save_usage(self):
        """Save usage data to file atomically to prevent corruption"""
        temp_file = f"{self.budget_file}.tmp"
        try:
            with open(temp_file, 'w') as f:
                json.dump(self.data, f, indent=2)
            # Atomic rename (works on Unix, on Windows requires os.replace)
            os.replace(temp_file, self.budget_file)
        except Exception as e:
            logger.error("❌ Error saving budget usage: %s", e)
            if os.path.exists(temp_file):
                os.remove(temp_file)
    
    def reset_if_new_month(self):
        """Reset counter if it's a new month"""
        current_month = datetime.now().strftime("%Y-%m")
        if self.data["current_month"] != current_month:
            logger.info("📅 New month detected. Resetting budget tracker.")
            logger.info("📊 Previous month (%s) spent: $%.4f", self.data['current_month'], self.data['total_spent'])
            self.data = {
                "current_month": current_month,
                "total_spent": 0.0,
                "requests": 0,
                "tokens_used": 0,
                "breakdown": {}
            }
            self.save_usage()
    
    def can_make_request(
        self,
        estimated_tokens=5000,
        *,
        estimated_output_tokens=0,
        estimated_thoughts_tokens=0,
        model_name="gemini-2.5-flash",
    ):
        """Check canonical logged spend plus the projected request cost."""
        self.reset_if_new_month()
        self.reset_if_new_day()

        projected_cost = estimate_gemini_cost(
            model_name,
            prompt_tokens=estimated_tokens,
            output_tokens=estimated_output_tokens,
            thoughts_tokens=estimated_thoughts_tokens,
        )
        if projected_cost is None:
            logger.warning(
                "Unknown model pricing for %s; using Gemini 2.5 Flash as the budget fallback.",
                model_name,
            )
            projected_cost = estimate_gemini_cost(
                "gemini-2.5-flash",
                prompt_tokens=estimated_tokens,
                output_tokens=estimated_output_tokens,
                thoughts_tokens=estimated_thoughts_tokens,
            ) or 0.0

        try:
            now = datetime.now(timezone.utc)
            conn = db.get_db_connection(timeout=10)
            try:
                monthly_spent, _ = estimate_logged_ai_cost(
                    conn,
                    timestamp_prefix=now.strftime("%Y-%m"),
                    fallback_model="gemini-2.5-flash",
                )
                daily_spent, _ = estimate_logged_ai_cost(
                    conn,
                    timestamp_prefix=now.strftime("%Y-%m-%d"),
                    fallback_model="gemini-2.5-flash",
                )
            finally:
                conn.close()
        except Exception as exc:
            logger.warning(
                "Canonical budget lookup failed; using legacy fallback ledger: %s",
                exc,
            )
            monthly_spent = float(self.data.get("total_spent", 0.0) or 0.0)
            daily_spent = float(self.data.get("daily_spent", 0.0) or 0.0)

        projected_total = monthly_spent + projected_cost

        # 1. Check Monthly Cap
        if projected_total > self.monthly_cap:
            logger.warning("🚨 MONTHLY BUDGET CAP REACHED!")
            logger.warning("   Current estimated spend: $%.4f", monthly_spent)
            logger.warning("   Monthly cap: $%.2f", self.monthly_cap)
            return False

        # 2. Check Daily Safety Cap
        projected_daily = daily_spent + projected_cost
        if projected_daily > self.daily_cap:
            logger.warning("🚨 DAILY SPEND LIMIT REACHED ($%s)!", self.daily_cap)
            logger.warning("   Today's estimated spend: $%.4f", daily_spent)
            return False
        
        return True

    def reset_if_new_day(self):
        """Reset daily tracking if it's a new day"""
        today = datetime.now().strftime("%Y-%m-%d")
        if self.data.get("current_day") != today:
            logger.info("📅 New day detected (%s). Resetting daily tracker.", today)
            self.data["current_day"] = today
            self.data["daily_spent"] = 0.0
            self.save_usage()
    
    def log_request(
        self,
        input_tokens=0,
        output_tokens=0,
        category="Uncategorized",
        *,
        thoughts_tokens=0,
        cached_input_tokens=0,
        model_name="gemini-2.5-flash",
    ):
        """Maintain the legacy fallback ledger using current model pricing."""
        input_tokens = max(0, int(input_tokens or 0))
        output_tokens = max(0, int(output_tokens or 0))
        thoughts_tokens = max(0, int(thoughts_tokens or 0))
        cached_input_tokens = max(0, int(cached_input_tokens or 0))

        # Reload to ensure we have latest data from other processes
        self.load_usage()
        self.reset_if_new_month()
        
        cost = estimate_gemini_cost(
            model_name,
            prompt_tokens=input_tokens,
            output_tokens=output_tokens,
            thoughts_tokens=thoughts_tokens,
            cached_input_tokens=cached_input_tokens,
        )
        if cost is None:
            cost = estimate_gemini_cost(
                "gemini-2.5-flash",
                prompt_tokens=input_tokens,
                output_tokens=output_tokens,
                thoughts_tokens=thoughts_tokens,
                cached_input_tokens=cached_input_tokens,
            ) or 0.0
        
        self.data["total_spent"] += cost
        self.data["daily_spent"] = self.data.get("daily_spent", 0.0) + cost
        self.data["requests"] += 1
        self.data["tokens_used"] += input_tokens + output_tokens + thoughts_tokens
        
        # Ensure breakdown exists
        if "breakdown" not in self.data:
            self.data["breakdown"] = {}
            
        # Track category breakdown
        if category not in self.data["breakdown"]:
            self.data["breakdown"][category] = 0.0
        self.data["breakdown"][category] += cost
        
        self.save_usage()
        
        # Print status every 10 requests
        if self.data["requests"] % 10 == 0:
            self.print_status()
    
    def print_status(self):
        """Print current budget status with breakdown"""
        percentage = (self.data["total_spent"] / self.monthly_cap) * 100
        logger.info("💰 Budget Status (%s)", self.data['current_month'])
        logger.info("   Spent: $%.4f / $%.2f (%.1f%%)", self.data['total_spent'], self.monthly_cap, percentage)
        logger.info("   Requests: %d", self.data['requests'])
        logger.info("   Tokens: %s", f"{self.data['tokens_used']:,}")
        
        if self.data.get("breakdown"):
            logger.info("   --- Cost Breakdown ---")
            # Sort by highest cost
            sorted_cats = sorted(self.data["breakdown"].items(), key=lambda x: x[1], reverse=True)
            for cat, amount in sorted_cats:
                cat_percent = (amount / self.data['total_spent']) * 100 if self.data['total_spent'] > 0 else 0
                logger.info("   • %-20s: $%.4f (%.1f%%)", cat, amount, cat_percent)

        if percentage > 80:
            logger.warning("   ⚠️  WARNING: %.1f%% of budget used!", percentage)

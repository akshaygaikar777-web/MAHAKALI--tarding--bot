"""MAHAKALI SUPREME V9 - Multi-Timeframe + Hybrid AI Filter + Live Exit Monitor.
Research/alert/paper mode ONLY. No broker connection and no real orders.

Install: pip install python-telegram-bot apscheduler flask requests numpy pytz feedparser
Required env: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
Optional env:
  STARTING_CAPITAL=100000
  RISK_PER_TRADE=0.01
  MAX_DAILY_LOSS=0.03
  MAX_ACTIVE_TRADES=3
  AI_FILTER_ENABLED=true
  MTF_FILTER_ENABLED=true
  AUTO_SQUAREOFF_TIME=15:15
"""
import os, asyncio, logging, re, json, threading
from datetime import datetime, time as dtime
from pathlib import Path

import numpy as np
import pytz
import requests
import feedparser
from flask import Flask
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, ContextTypes, filters

IST = pytz.timezone('Asia/Kolkata')
TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', '').strip()
CHAT_ID = os.getenv('TELEGRAM_CHAT_ID', '').strip()
AI_URL = os.getenv('AI_URL', 'https://text.pollinations.ai/').strip()
STARTING_CAPITAL = float(os.getenv('STARTING_CAPITAL', '100000'))
RISK_PER_TRADE = float(os.getenv('RISK_PER_TRADE', '0.01'))
MAX_DAILY_LOSS = float(os.getenv('MAX_DAILY_LOSS', '0.03'))
MAX_ACTIVE_TRADES = int(os.getenv('MAX_ACTIVE_TRADES', '3'))
AI_FILTER_ENABLED = os.getenv('AI_FILTER_ENABLED', 'true').lower() in ('1', 'true

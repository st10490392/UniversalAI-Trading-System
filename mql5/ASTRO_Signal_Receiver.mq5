#property strict
#property version   "1.10"
#property description "Polls expiring Phantom Fund directives and sizes on this terminal."

input string HubUrl = "https://127.0.0.1:8443/v1/directives";
input string BearerToken = "REPLACE_WITH_ACCOUNT_TOKEN";
input int PollSeconds = 5;
input long MagicNumber = 730021;
input bool EnableExecution = false;
input string BrokerSymbolPrefix = "";
input string BrokerSymbolSuffix = "";
input string ExpectedAccountId = "";
input long ExpectedAccountLogin = 0;
input string ExpectedServer = "";
input string AllowedSymbols = "EURUSD,GBPUSD";
string seen[];

string AccountKey() {
   return "ASTRO_A_"+(string)AccountInfoInteger(ACCOUNT_LOGIN)+"_"+AccountInfoString(ACCOUNT_SERVER);
}
bool AccountMatches() {
   return ExpectedAccountId!="" && ExpectedAccountLogin>0 && ExpectedServer!="" &&
      AccountInfoInteger(ACCOUNT_LOGIN)==ExpectedAccountLogin && AccountInfoString(ACCOUNT_SERVER)==ExpectedServer;
}
bool AllowedSymbol(const string symbol) {
   return symbol!="" && StringFind(","+AllowedSymbols+",",","+symbol+",")>=0;
}

bool LocalRiskBudget(const double fraction,const double cap,const double daily_limit,
                     const double dd_limit,const double baseline,double &budget) {
   budget=0;
   double equity=AccountInfoDouble(ACCOUNT_EQUITY), balance=AccountInfoDouble(ACCOUNT_BALANCE);
   if(!MathIsValidNumber(equity) || equity<=0 || balance<=0 || fraction<=0 || fraction>1 ||
      cap<=0 || daily_limit<=0 || dd_limit<=0 || baseline<=0) return false;
   datetime utc=TimeGMT(), server=TimeTradeServer();
   if(utc<=0 || server<=0) return false;
   long offset=(long)(server-utc);
   datetime day_start=(datetime)(((long)(utc+7200)/86400)*86400-7200+offset);
   if(!HistorySelect(day_start,server)) return false;
   double realized=0;
   for(int i=0;i<HistoryDealsTotal();i++) {
      ulong ticket=HistoryDealGetTicket(i);
      if(ticket==0) return false;
      long type=HistoryDealGetInteger(ticket,DEAL_TYPE);
      if(type==DEAL_TYPE_BUY || type==DEAL_TYPE_SELL)
         realized+=HistoryDealGetDouble(ticket,DEAL_PROFIT)+HistoryDealGetDouble(ticket,DEAL_SWAP)+
            HistoryDealGetDouble(ticket,DEAL_COMMISSION)+HistoryDealGetDouble(ticket,DEAL_FEE);
   }
   double daily_pnl=realized+equity-balance-AccountInfoDouble(ACCOUNT_CREDIT);
   string peak_key=AccountKey()+"_PEAK";
   double peak=GlobalVariableCheck(peak_key)?GlobalVariableGet(peak_key):baseline;
   peak=MathMax(baseline,MathMax(peak,equity));
   if(GlobalVariableSet(peak_key,peak)==0) return false;
   double remaining_dd=dd_limit-(peak-equity), remaining_day=daily_limit+daily_pnl;
   if(!MathIsValidNumber(daily_pnl) || remaining_dd<=0 || remaining_day<=0) return false;
   budget=MathMin(MathMin(equity,baseline)*fraction,MathMin(cap,MathMin(remaining_dd,remaining_day)));
   GlobalVariablesFlush();
   return MathIsValidNumber(budget) && budget>0;
}

string PersistentKey(const string id) {
   string key=AccountKey()+"_"+id;
   StringReplace(key,":","_"); StringReplace(key,".","_");
   return StringSubstr(key,0,63);
}
bool WasSeen(const string id) {
   for(int i=0;i<ArraySize(seen);i++) if(seen[i]==id) return true;
   if(GlobalVariableCheck(PersistentKey(id))) return true;
   for(int i=OrdersTotal()-1;i>=0;i--) {
      ulong ticket=OrderGetTicket(i);
      if(ticket>0 && OrderGetInteger(ORDER_MAGIC)==MagicNumber && OrderGetString(ORDER_COMMENT)==StringSubstr(id,0,31)) return true;
   }
   for(int i=PositionsTotal()-1;i>=0;i--) {
      ulong ticket=PositionGetTicket(i);
      if(ticket>0 && PositionGetInteger(POSITION_MAGIC)==MagicNumber && PositionGetString(POSITION_COMMENT)==StringSubstr(id,0,31)) return true;
   }
   return false;
}
void Remember(const string id) {
   int n=ArraySize(seen); ArrayResize(seen,n+1); seen[n]=id;
   GlobalVariableSet(PersistentKey(id),(double)TimeGMT());
   GlobalVariablesFlush();
}

string ResolveSymbol(const string source) {
   if(SymbolSelect(source,true)) return source;
   string mapped=BrokerSymbolPrefix+source+BrokerSymbolSuffix;
   if(SymbolSelect(mapped,true)) return mapped;
   return "";
}

datetime ParseUtc(const string iso) {
   if(StringLen(iso)<20 || StringSubstr(iso,4,1)!="-" || StringSubstr(iso,7,1)!="-" ||
      StringSubstr(iso,10,1)!="T" || StringSubstr(iso,13,1)!=":" || StringSubstr(iso,16,1)!=":") return 0;
   for(int i=0;i<19;i++) {
      if(i==4 || i==7 || i==10 || i==13 || i==16) continue;
      ushort ch=StringGetCharacter(iso,i); if(ch<48 || ch>57) return 0;
   }
   int p=19;
   if(StringSubstr(iso,p,1)==".") {
      int start=++p;
      while(p<StringLen(iso) && StringGetCharacter(iso,p)>=48 && StringGetCharacter(iso,p)<=57) p++;
      if(p==start || p-start>6) return 0;
   }
   string suffix=StringSubstr(iso,p);
   if(suffix!="Z" && suffix!="+00:00") return 0;
   MqlDateTime parts={};
   parts.year=(int)StringToInteger(StringSubstr(iso,0,4));
   parts.mon=(int)StringToInteger(StringSubstr(iso,5,2));
   parts.day=(int)StringToInteger(StringSubstr(iso,8,2));
   parts.hour=(int)StringToInteger(StringSubstr(iso,11,2));
   parts.min=(int)StringToInteger(StringSubstr(iso,14,2));
   parts.sec=(int)StringToInteger(StringSubstr(iso,17,2));
   datetime result=StructToTime(parts);
   MqlDateTime check={}; TimeToStruct(result,check);
   if(check.year!=parts.year || check.mon!=parts.mon || check.day!=parts.day ||
      check.hour!=parts.hour || check.min!=parts.min || check.sec!=parts.sec) return 0;
   return result;
}

bool NewYorkSummer(const datetime utc) {
   MqlDateTime tm={}; TimeToStruct(utc,tm);
   MqlDateTime first={}; first.year=tm.year; first.mon=3; first.day=1; first.hour=7;
   datetime march=StructToTime(first); TimeToStruct(march,first);
   datetime start=march+(7-first.day_of_week)%7*86400+7*86400;
   first.mon=11; first.day=1; first.hour=6;
   datetime november=StructToTime(first); TimeToStruct(november,first);
   datetime end=november+(7-first.day_of_week)%7*86400;
   return utc>=start && utc<end;
}
bool InSession(const string window,const datetime utc) {
   MqlDateTime tm={}; TimeToStruct(utc,tm);
   if(tm.day_of_week==0 || tm.day_of_week==6) return false;
   int minutes=tm.hour*60+tm.min;
   if(window=="london") return minutes>=465 && minutes<600;
   if(window!="nyse") return false;
   minutes-=NewYorkSummer(utc)?240:300;
   return minutes>=570 && minutes<660;
}
datetime SessionEndUtc(const string window,const datetime utc) {
   return (datetime)(((long)utc/86400)*86400+(window=="london"?10:(NewYorkSummer(utc)?15:16))*3600);
}

string WindowTradeKey(const string window) {
   datetime sast=TimeGMT()+2*60*60;
   MqlDateTime tm={}; TimeToStruct(sast,tm);
   string key="ASTRO_T_"+(string)AccountInfoInteger(ACCOUNT_LOGIN)+"_"+
      (string)tm.year+StringFormat("%02d%02d",tm.mon,tm.day)+"_"+window;
   StringReplace(key,"-","_");
   return StringSubstr(key,0,63);
}

bool SizeLocally(const string symbol,const string side,const double entry,const double stop,
                 const double risk_budget,const double spread_risk_fraction,
                 double &lots) {
   lots=0;
   MqlTick tick={};
   if(!SymbolInfoTick(symbol,tick) || tick.ask<=tick.bid || tick.bid<=0 ||
      TimeTradeServer()-(datetime)tick.time>30 || spread_risk_fraction<=0 || spread_risk_fraction>1) return false;
   double distance=MathAbs(entry-stop);
   if(distance<=0 || (tick.ask-tick.bid)>distance*spread_risk_fraction) return false;
   if((side=="long" && entry>=tick.ask) || (side=="short" && entry<=tick.bid)) return false;
   ENUM_ORDER_TYPE calc_type=(side=="long")?ORDER_TYPE_BUY:ORDER_TYPE_SELL;
   double one_lot_pnl=0;
   if(!OrderCalcProfit(calc_type,symbol,1.0,entry,stop,one_lot_pnl) || one_lot_pnl>=0) return false;
   double per_lot_loss=MathAbs(one_lot_pnl);
   double equity=AccountInfoDouble(ACCOUNT_EQUITY);
   if(!MathIsValidNumber(per_lot_loss) || per_lot_loss<=0 || equity<=0 || risk_budget<=0) return false;
   double step=SymbolInfoDouble(symbol,SYMBOL_VOLUME_STEP);
   double min_volume=SymbolInfoDouble(symbol,SYMBOL_VOLUME_MIN);
   double max_volume=SymbolInfoDouble(symbol,SYMBOL_VOLUME_MAX);
   if(step<=0 || min_volume<=0 || max_volume<min_volume || risk_budget<=0) return false;
   lots=MathFloor((risk_budget/per_lot_loss)/step+1e-10)*step;
   lots=NormalizeDouble(lots,8);
   if(lots<min_volume || lots>max_volume) { lots=0; return false; }
   double actual_pnl=0;
   if(!OrderCalcProfit(calc_type,symbol,lots,entry,stop,actual_pnl) || MathAbs(actual_pnl)>risk_budget+0.000001) {
      lots=0; return false;
   }
   return true;
}

int OnInit() {
   if(StringFind(BearerToken,"REPLACE_")==0) { Print("Configure the account token before starting receiver."); return INIT_PARAMETERS_INCORRECT; }
   if(!EnableExecution) { Print("Receiver is locked. Enable explicitly after approving live trading."); return INIT_SUCCEEDED; }
   if(!AccountMatches() || StringFind(HubUrl,"https://")!=0 || BearerToken=="") return INIT_PARAMETERS_INCORRECT;
   if(!GlobalVariableTemp(AccountKey()+"_LOCK")) return INIT_FAILED;
   EventSetTimer(MathMax(1,PollSeconds));
   return INIT_SUCCEEDED;
}
void OnDeinit(const int reason) { EventKillTimer(); }

void OnTimer() {
   if(!EnableExecution || !AccountMatches()) return;
   string lock_key=AccountKey()+"_LOCK";
   if(!GlobalVariableSetOnCondition(lock_key,1,0)) return;
   PollDirectives();
   GlobalVariableSet(lock_key,0);
}

bool PostReceipt(const string endpoint,const string id,const string status,const string detail) {
   // Reject JSON metacharacters rather than constructing an ambiguous request.
   if(StringFind(id,"\"")>=0 || StringFind(id,"\\")>=0) return false;
   int path=StringFind(HubUrl,"/v1/directives"); if(path<0) return false;
   string body="{\"signal_id\":\""+id+"\"";
   if(status!="") body+=",\"status\":\""+status+"\",\"detail\":\""+detail+"\"";
   body+="}";
   char data[], result[]; StringToCharArray(body,data,0,WHOLE_ARRAY,CP_UTF8);
   ArrayResize(data,ArraySize(data)-1);
   string headers="Authorization: Bearer "+BearerToken+"\r\nContent-Type: application/json\r\n", response_headers;
   int code=WebRequest("POST",StringSubstr(HubUrl,0,path)+endpoint,headers,5000,data,result,response_headers);
   return code==200 || code==202;
}
bool ClaimDirective(const string id) { return PostReceipt("/v1/claim",id,"",""); }
void AckDirective(const string id,const string status,const string detail) {
   if(!PostReceipt("/v1/ack",id,status,detail)) Print("Receipt failed; reservation retained: ",id);
}

void PollDirectives() {
   char result[]; string headers="Authorization: Bearer "+BearerToken+"\r\n";
   char data[]; string response_headers;
   int code=WebRequest("GET",HubUrl,headers,5000,data,result,response_headers);
   if(code!=200) { Print("Signal hub poll failed: ",code," ",GetLastError()); return; }
   string json=CharArrayToString(result,0,-1,CP_UTF8);
   int cursor=StringFind(json,"\"directives\""); if(cursor<0) return;
   cursor+=12; SkipSpace(json,cursor);
   if(StringSubstr(json,cursor++,1)!=":") return;
   SkipSpace(json,cursor); if(StringSubstr(json,cursor++,1)!="[") return;
   while(cursor<StringLen(json)) {
      SkipSpace(json,cursor); if(StringSubstr(json,cursor,1)=="]") break;
      if(StringSubstr(json,cursor,1)!="{") return;
      int obj_end=StringFind(json,"}",cursor); if(obj_end<0) return;
      string obj=StringSubstr(json,cursor,obj_end-cursor+1);
      cursor=obj_end+1; SkipSpace(json,cursor);
      if(StringSubstr(json,cursor,1)==",") cursor++;
      else if(StringSubstr(json,cursor,1)!="]") return;
      string id=JsonString(obj,"signal_id");
      if(id=="" || StringLen(id)>160) continue;
      if(WasSeen(id) || !JsonBool(obj,"execution_enabled") || JsonString(obj,"status")!="approved") continue;
      string raw_symbol=JsonString(obj,"symbol"), side=JsonString(obj,"side");
      if(JsonString(obj,"account_id")!=ExpectedAccountId || !AllowedSymbol(raw_symbol) ||
         JsonString(obj,"account_server")!=ExpectedServer) continue;
      string currency=JsonString(obj,"currency");
      string window=JsonString(obj,"window"), expiry_raw=JsonString(obj,"expires_at");
      string symbol=ResolveSymbol(raw_symbol);
      datetime expiry=ParseUtc(expiry_raw);
      datetime created=ParseUtc(JsonString(obj,"created_at")), utc=TimeGMT();
      if(created<=0 || created>utc || expiry<=utc || expiry<=created || expiry-created>900 || !InSession(window,utc)) continue;
      expiry=(datetime)MathMin((long)expiry,(long)SessionEndUtc(window,utc));
      double entry=JsonNumber(obj,"entry"), sl=JsonNumber(obj,"stop_loss"), tp=JsonNumber(obj,"take_profit");
      double risk_fraction=JsonNumber(obj,"risk_fraction"), max_risk=JsonNumber(obj,"max_risk_per_trade");
      double daily_limit=JsonNumber(obj,"daily_loss_limit"), dd_limit=JsonNumber(obj,"max_drawdown_loss");
      double baseline=JsonNumber(obj,"baseline_equity");
      double max_spread_fraction=JsonNumber(obj,"max_spread_risk_fraction");
      double score=JsonNumber(obj,"score"), login=JsonNumber(obj,"account_login");
      int max_positions=(int)JsonNumber(obj,"max_positions"), max_trades=(int)JsonNumber(obj,"max_trades_per_window");
      double point=SymbolInfoDouble(symbol,SYMBOL_POINT);
      double risk=MathAbs(entry-sl), reward=(side=="long")?tp-entry:entry-tp;
      if(symbol=="" || (side!="long" && side!="short") || entry<=0 || sl<=0 || tp<=0 ||
         (window!="london" && window!="nyse") || currency=="" || AccountInfoString(ACCOUNT_CURRENCY)!=currency ||
         score<8.0 || score>10.0 || expiry<=TimeGMT() || point<=0 || risk<=0 ||
         MathAbs(reward-2.0*risk)>MathMax(point*0.5,1e-9)) continue;
      if(login<=0 || (long)login!=ExpectedAccountLogin || !AccountMatches()) continue;
      if((side=="long" && sl>=entry) || (side=="short" && sl<=entry)) continue;
      if(max_positions<=0 || max_trades<=0 || PositionsTotal()+OrdersTotal()>=max_positions) continue;
      string window_key=WindowTradeKey(window);
      double used_trades=GlobalVariableCheck(window_key)?GlobalVariableGet(window_key):0;
      if(max_trades>0 && used_trades>=max_trades) continue;
      double lots=0, risk_budget=0;
      if(!LocalRiskBudget(risk_fraction,max_risk,daily_limit,dd_limit,baseline,risk_budget)) continue;
      if(!SizeLocally(symbol,side,entry,sl,risk_budget,max_spread_fraction,lots)) continue;
      MqlTradeRequest req={}; MqlTradeResult res={};
      req.action=TRADE_ACTION_PENDING; req.symbol=symbol; req.volume=lots; req.magic=MagicNumber;
      req.type=(side=="long")?ORDER_TYPE_BUY_LIMIT:ORDER_TYPE_SELL_LIMIT; req.price=entry; req.sl=sl; req.tp=tp;
      req.type_time=ORDER_TIME_SPECIFIED; req.expiration=expiry+(TimeTradeServer()-TimeGMT()); req.type_filling=ORDER_FILLING_RETURN;
      req.comment=StringSubstr(id,0,31);
      MqlTradeCheckResult check={};
      if(!OrderCheck(req,check)) continue;
      if(!ClaimDirective(id)) continue;
      // Reserve before sending: ambiguous network failures must never retry a directive.
      Remember(id);
      if(GlobalVariableSet(window_key,used_trades+1)==0) continue;
      GlobalVariablesFlush();
      if(OrderSend(req,res) && (res.retcode==TRADE_RETCODE_DONE || res.retcode==TRADE_RETCODE_PLACED)) {
         AckDirective(id,"submitted",(string)res.order);
         Print("Directive submitted: ",id);
      } else {
         AckDirective(id,"rejected",(string)res.retcode);
         Print("Directive order rejected for ",id,": ",res.retcode," ",res.comment);
      }
   }
}

void SkipSpace(const string text,int &p) {
   while(p<StringLen(text)) {
      ushort ch=StringGetCharacter(text,p);
      if(ch!=32 && ch!=9 && ch!=10 && ch!=13) break;
      p++;
   }
}
bool ReadJsonString(const string text,int &p,string &value) {
   if(StringSubstr(text,p++,1)!="\"") return false;
   int start=p;
   while(p<StringLen(text) && StringSubstr(text,p,1)!="\"") {
      // Directives are flat scalars. Escapes/control characters are not accepted.
      ushort ch=StringGetCharacter(text,p);
      if(ch<32 || ch==92 || ch==123 || ch==125) return false;
      p++;
   }
   if(p>=StringLen(text)) return false;
   value=StringSubstr(text,start,p-start); p++; return true;
}
bool DigitAt(const string text,const int p) {
   return p<StringLen(text) && StringGetCharacter(text,p)>=48 && StringGetCharacter(text,p)<=57;
}
bool ValidNumberToken(const string token) {
   int p=0, n=StringLen(token); if(n==0) return false;
   if(StringSubstr(token,p,1)=="-") p++;
   if(!DigitAt(token,p)) return false;
   if(StringSubstr(token,p,1)=="0") p++;
   else while(DigitAt(token,p)) p++;
   if(StringSubstr(token,p,1)==".") {
      p++; int start=p; while(DigitAt(token,p)) p++; if(p==start) return false;
   }
   if(p<n && (StringGetCharacter(token,p)==101 || StringGetCharacter(token,p)==69)) {
      p++; if(StringSubstr(token,p,1)=="+" || StringSubstr(token,p,1)=="-") p++;
      int start=p; while(DigitAt(token,p)) p++; if(p==start) return false;
   }
   return p==n;
}
bool JsonValue(const string obj,const string key,string &value,bool &quoted) {
   int p=0; SkipSpace(obj,p); if(StringSubstr(obj,p++,1)!="{") return false;
   string keys[]; bool found=false;
   while(p<StringLen(obj)) {
      SkipSpace(obj,p); string name="", token="";
      if(!ReadJsonString(obj,p,name)) return false;
      for(int i=0;i<ArraySize(keys);i++) if(keys[i]==name) return false;
      int count=ArraySize(keys); ArrayResize(keys,count+1); keys[count]=name;
      SkipSpace(obj,p); if(StringSubstr(obj,p++,1)!=":") return false;
      SkipSpace(obj,p); bool is_string=StringSubstr(obj,p,1)=="\"";
      if(is_string) { if(!ReadJsonString(obj,p,token)) return false; }
      else {
         int start=p;
         while(p<StringLen(obj) && StringSubstr(obj,p,1)!="," && StringSubstr(obj,p,1)!="}" &&
               StringGetCharacter(obj,p)!=32 && StringGetCharacter(obj,p)!=9 &&
               StringGetCharacter(obj,p)!=10 && StringGetCharacter(obj,p)!=13) p++;
         token=StringSubstr(obj,start,p-start);
         if(token!="true" && token!="false" && token!="null" && !ValidNumberToken(token)) return false;
      }
      if(name==key) { value=token; quoted=is_string; found=true; }
      SkipSpace(obj,p);
      if(StringSubstr(obj,p,1)=="}") { p++; SkipSpace(obj,p); return found && p==StringLen(obj); }
      if(StringSubstr(obj,p++,1)!=",") return false;
   }
   return false;
}
string JsonString(const string obj,const string key) {
   string value=""; bool quoted=false;
   return JsonValue(obj,key,value,quoted) && quoted?value:"";
}
double JsonNumber(const string obj,const string key) {
   string value=""; bool quoted=false;
   if(!JsonValue(obj,key,value,quoted) || quoted || !ValidNumberToken(value)) return 0;
   double result=StringToDouble(value); return MathIsValidNumber(result)?result:0;
}
bool JsonBool(const string obj,const string key) {
   string value=""; bool quoted=false;
   return JsonValue(obj,key,value,quoted) && !quoted && value=="true";
}

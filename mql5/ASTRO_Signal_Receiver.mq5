#property strict
#property version   "1.00"
#property description "Polls the Phantom Fund HTTPS signal hub and places bracketed directives."

input string HubUrl = "https://127.0.0.1:8443/v1/directives";
input string BearerToken = "REPLACE_WITH_ACCOUNT_TOKEN";
input int PollSeconds = 5;
input long MagicNumber = 730021;
input bool EnableExecution = false;
string seen[];

string PersistentKey(const string id) {
   string key="ASTRO_"+id;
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
   GlobalVariableSet(PersistentKey(id),(double)TimeCurrent());
}

int OnInit() {
   if(StringFind(BearerToken,"REPLACE_")==0) { Print("Configure the account token before starting receiver."); return INIT_PARAMETERS_INCORRECT; }
   if(!EnableExecution) { Print("Receiver is locked. Enable explicitly after approving live trading."); return INIT_SUCCEEDED; }
   EventSetTimer(MathMax(1,PollSeconds));
   return INIT_SUCCEEDED;
}
void OnDeinit(const int reason) { EventKillTimer(); }

void OnTimer() {
   char result[]; string headers="Authorization: Bearer "+BearerToken+"\r\n";
   char data[]; string response_headers;
   int code=WebRequest("GET",HubUrl,headers,5000,data,result,response_headers);
   if(code!=200) { Print("Signal hub poll failed: ",code," ",GetLastError()); return; }
   string json=CharArrayToString(result);
   // The receiver intentionally consumes a narrow flat directive format.
   int cursor=0;
   while((cursor=StringFind(json,"\"signal_id\":\"",cursor))>=0) {
      int id_start=cursor+13, id_end=StringFind(json,"\"",id_start); if(id_end<0) break;
      string id=StringSubstr(json,id_start,id_end-id_start); cursor=id_end;
      if(WasSeen(id)) continue;
      int obj_end=StringFind(json,"}",id_end); if(obj_end<0) break;
      string obj=StringSubstr(json,id_end,obj_end-id_end);
      string symbol=JsonString(obj,"symbol"), side=JsonString(obj,"side");
      double entry=JsonNumber(obj,"entry"), sl=JsonNumber(obj,"stop_loss"), tp=JsonNumber(obj,"take_profit"), lots=JsonNumber(obj,"lot_size");
      if(symbol=="" || (side!="long" && side!="short") || entry<=0 || sl<=0 || tp<=0 || lots<=0) continue;
      MqlTradeRequest req={}; MqlTradeResult res={};
      req.action=TRADE_ACTION_PENDING; req.symbol=symbol; req.volume=lots; req.magic=MagicNumber;
      req.type=(side=="long")?ORDER_TYPE_BUY_LIMIT:ORDER_TYPE_SELL_LIMIT; req.price=entry; req.sl=sl; req.tp=tp;
      req.type_time=ORDER_TIME_GTC; req.type_filling=ORDER_FILLING_RETURN; req.comment=StringSubstr(id,0,31);
      if(OrderSend(req,res) && (res.retcode==TRADE_RETCODE_DONE || res.retcode==TRADE_RETCODE_PLACED)) Remember(id);
      else Print("Directive order rejected for ",id,": ",res.retcode," ",res.comment);
   }
}

string JsonString(const string obj,const string key) {
   string marker="\""+key+"\":\""; int p=StringFind(obj,marker); if(p<0) return "";
   p+=StringLen(marker); int e=StringFind(obj,"\"",p); return e<0?"":StringSubstr(obj,p,e-p);
}
double JsonNumber(const string obj,const string key) {
   string marker="\""+key+"\":"; int p=StringFind(obj,marker); if(p<0) return 0;
   p+=StringLen(marker); while(p<StringLen(obj) && StringGetCharacter(obj,p)==32) p++;
   int e=p; while(e<StringLen(obj) && (StringGetCharacter(obj,e)==45 || StringGetCharacter(obj,e)==46 || (StringGetCharacter(obj,e)>=48 && StringGetCharacter(obj,e)<=57))) e++;
   return StringToDouble(StringSubstr(obj,p,e-p));
}

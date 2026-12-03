// RFC 7798: single NAL, aggregation packets, and fragmentation units (DONL=0).
const START=Buffer.from([0,0,0,1]);
export class H265Depayloader {
  constructor(onFrame,onLoss=()=>{}){this.onFrame=onFrame;this.onLoss=onLoss;this.parameters=new Map();this.reset();}
  reset(){this.timestamp=null;this.sequence=null;this.nals=[];this.fragment=null;this.bytes=0;this.damaged=false;}
  lose(){this.fragment=null;this.damaged=true;this.onLoss();}
  nal(data){
    if(data.length<2)return this.lose();
    const type=(data[0]>>1)&63;
    if(type>=48)return this.lose();
    if(type>=32&&type<=34)this.parameters.set(type,Buffer.from(data));
    this.bytes+=data.length;
    if(this.bytes>4*1024*1024)return this.lose();
    this.nals.push(Buffer.from(data));
  }
  push(packet){
    const {timestamp,sequenceNumber,marker}=packet.header,p=packet.payload;
    if(!p?.length)return;
    if(this.timestamp!==timestamp){
      if(this.timestamp!==null&&(this.fragment||this.nals.length))this.onLoss();
      this.timestamp=timestamp;this.nals=[];this.bytes=0;this.fragment=null;this.damaged=false;
    }
    if(this.sequence!==null&&sequenceNumber!==((this.sequence+1)&65535))this.lose();
    this.sequence=sequenceNumber;
    if(p.length<2)return this.lose();
    const type=(p[0]>>1)&63;
    if(type<48)this.nal(p);
    else if(type===48){
      let offset=2;
      while(offset+2<=p.length){const size=p.readUInt16BE(offset);offset+=2;if(size<2||offset+size>p.length)return this.lose();this.nal(p.subarray(offset,offset+size));offset+=size;}
      if(offset!==p.length)this.lose();
    }else if(type===49){
      if(p.length<4)return this.lose();
      const first=Boolean(p[2]&128),last=Boolean(p[2]&64),nalType=p[2]&63;
      if(nalType>=48||first&&last)return this.lose();
      if(first){
        if(this.fragment)this.lose();
        this.fragment={parts:[Buffer.from([(p[0]&129)|(nalType<<1),p[1]]),p.subarray(3)],size:p.length-1,type:nalType};
      }else if(this.fragment&&this.fragment.type===nalType){this.fragment.parts.push(p.subarray(3));this.fragment.size+=p.length-3;}
      else return this.lose();
      if(this.fragment.size>4*1024*1024)return this.lose();
      if(last){this.nal(Buffer.concat(this.fragment.parts));this.fragment=null;}
    }else this.lose();
    if(marker){
      if(this.fragment)this.lose();
      if(!this.damaged&&this.nals.length){
        const key=this.nals.some(n=>{const t=(n[0]>>1)&63;return t>=16&&t<=23;});
        let nals=this.nals;
        if(key)nals=[...[32,33,34].filter(t=>!nals.some(n=>((n[0]>>1)&63)===t)).flatMap(t=>this.parameters.has(t)?[this.parameters.get(t)]:[]),...nals];
        this.onFrame({data:Buffer.concat(nals.flatMap(n=>[START,n])),key,timestamp,receivedAt:Date.now()});
      }
      this.nals=[];this.bytes=0;
    }
  }
}

export function annexBNals(data){
  const starts=[];
  for(let i=0;i<data.length-3;i++){
    if(data[i]===0&&data[i+1]===0&&data[i+2]===1){starts.push([i,3]);i+=2;}
    else if(data[i]===0&&data[i+1]===0&&data[i+2]===0&&data[i+3]===1){starts.push([i,4]);i+=3;}
  }
  return starts.map(([at,size],i)=>data.subarray(at+size,starts[i+1]?.[0]??data.length)).filter(n=>n.length>=2);
}

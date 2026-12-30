"""ISAAC64 密钥流（纯 Python）。微信朋友圈图片/视频 CDN 内容按 <url key="..."> 作种子生成密钥流，与整个文件逐字节 XOR（2026-11-30 实测图片需全文件 XOR，只解前 128KB 图片下半截是坏的）。"""
M=(1<<64)-1
class Isaac64:
    def __init__(self, seed):
        self.mm=[0]*256; self.randrsl=[0]*256; self.aa=self.bb=self.cc=0
        self.randrsl[0]=seed & M
        self._init(True); self.cnt=256
    def _mix(self,a,b,c,d,e,f,g,h):
        a=(a-e)&M; f^=(h>>9); h=(h+a)&M
        b=(b-f)&M; g^=(a<<9)&M; a=(a+b)&M
        c=(c-g)&M; h^=(b>>23); b=(b+c)&M
        d=(d-h)&M; a^=(c<<15)&M; c=(c+d)&M
        e=(e-a)&M; b^=(d>>14); d=(d+e)&M
        f=(f-b)&M; c^=(e<<20)&M; e=(e+f)&M
        g=(g-c)&M; d^=(f>>17); f=(f+g)&M
        h=(h-d)&M; e^=(g<<14)&M; g=(g+h)&M
        return a,b,c,d,e,f,g,h
    def _init(self,flag):
        a=b=c=d=e=f=g=h=0x9e3779b97f4a7c13
        for _ in range(4): a,b,c,d,e,f,g,h=self._mix(a,b,c,d,e,f,g,h)
        for p in (0,1) if flag else (0,):
            src=self.randrsl if p==0 else self.mm
            for i in range(0,256,8):
                if flag:
                    a=(a+src[i])&M;b=(b+src[i+1])&M;c=(c+src[i+2])&M;d=(d+src[i+3])&M
                    e=(e+src[i+4])&M;f=(f+src[i+5])&M;g=(g+src[i+6])&M;h=(h+src[i+7])&M
                a,b,c,d,e,f,g,h=self._mix(a,b,c,d,e,f,g,h)
                self.mm[i:i+8]=[a,b,c,d,e,f,g,h]
        self._isaac()
    def _isaac(self):
        mm=self.mm; self.cc=(self.cc+1)&M; self.bb=(self.bb+self.cc)&M
        a,b=self.aa,self.bb
        for i in range(256):
            x=mm[i]; r=i&3
            if r==0: a=(~(a^((a<<21)&M)))&M
            elif r==1: a=a^(a>>5)
            elif r==2: a=a^((a<<12)&M)
            else: a=a^(a>>33)
            a=(a+mm[(i+128)&255])&M
            y=(mm[(x>>3)&255]+a+b)&M; mm[i]=y
            b=(mm[(y>>11)&255]+x)&M; self.randrsl[i]=b
        self.aa,self.bb=a,b; self.cnt=256
    def next(self):
        if self.cnt==0: self._isaac()
        self.cnt-=1
        return self.randrsl[self.cnt]
def keystream(seed,n):
    r=Isaac64(seed); out=bytearray()
    while len(out)<n: out+=r.next().to_bytes(8,'big')
    return bytes(out[:n])

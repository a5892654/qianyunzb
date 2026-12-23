// Keep frame encoding away from the animation loop.
let surface, context, output=Promise.resolve();
onmessage=({data:frame})=>{
  try{
    if(!surface){
      surface=new OffscreenCanvas(frame.width,frame.height);
      context=surface.getContext('bitmaprenderer');
    }
    context.transferFromImageBitmap(frame);
    // Keep the render order even when a later JPEG finishes first.
    const encoded=surface.convertToBlob({type:'image/jpeg',quality:.91})
      // Transfer the bytes, so queued WebSocket sends don't retain browser blobs.
      .then(blob=>blob.arrayBuffer())
      .catch(e=>JSON.stringify({error:'舞台编码失败 · '+e.message}));
    output=output.then(()=>encoded).then(data=>postMessage(data,typeof data==='string'?[]:[data]));
  }catch(e){postMessage(JSON.stringify({error:'舞台编码失败 · '+e.message}))}
};
